"""Exercise linked Flash syscall wait and return handling against simulated SWD."""

import argparse
import struct
import sys
from itertools import chain, repeat
from pathlib import Path

from test_burn_time import Firmware, U32_MASK, read_axf


ACK_OK = 1
ACK_WAIT = 2
ACK_NO_REPLY = 7
DHCSR = 0xE000EDF0
C_DEBUGEN = 1
S_HALT = 1 << 17
WAIT_FAILED = 0xDEE2
READ_FAILED = 0xDEE3
TIMEOUT_MS = 15_000
LINK_GRACE_MS = 100
CYCLES_PER_MS = 96_000


def simulate(image, statuses, *, duration_ms=10, start_cycles=0, r0=0, read_ok=True,
             max_polls=400):
    from unicorn import UC_HOOK_CODE

    device = Firmware(image)
    symbols = device.symbols
    regs = device.regs
    uc = device.uc
    polls = register_reads = 0
    uc.mem_write(symbols["SystemCoreClock"], struct.pack("<I", CYCLES_PER_MS * 1000))

    def return_to_caller(result):
        uc.reg_write(regs.UC_ARM_REG_R0, result)
        uc.reg_write(regs.UC_ARM_REG_PC, uc.reg_read(regs.UC_ARM_REG_LR))

    def step(_uc, _address, _size, symbol):
        nonlocal polls, register_reads
        if symbol == "swd_write_debug_state":
            return_to_caller(1)
        elif symbol == "swd_read_word":
            assert uc.reg_read(regs.UC_ARM_REG_R0) == DHCSR
            polls += 1
            assert polls <= max_polls, "SWD halt polling exceeded its bound"
            device.set_cycles(start_cycles + polls * duration_ms * CYCLES_PER_MS)
            ack, status = next(statuses)
            uc.mem_write(symbols["last_ack"], bytes([ack]))
            if ack == ACK_OK:
                uc.mem_write(uc.reg_read(regs.UC_ARM_REG_R1), struct.pack("<I", status))
            return_to_caller(int(ack == ACK_OK))
        else:
            register_reads += 1
            assert uc.reg_read(regs.UC_ARM_REG_R0) == 0
            if read_ok:
                uc.mem_write(uc.reg_read(regs.UC_ARM_REG_R1), struct.pack("<I", r0))
            return_to_caller(int(read_ok))

    for name in ("swd_write_debug_state", "swd_read_word", "swd_read_core_register"):
        address = symbols[name] & ~1
        uc.hook_add(UC_HOOK_CODE, step, name, begin=address, end=address)

    device.set_cycles(start_cycles)
    uc.mem_write(symbols["dap_channel"], b"\0")
    uc.mem_write(device.SNAPSHOT, struct.pack("<3I", 0x20000001, 0x200002B8, 0x20000400))
    device.STACK_TOP -= 8  # Leave room for the two stack-passed arguments, both zero.
    # Emulate G0001 EraseChip, which receives arg1=0, so stale R0 could look like success.
    result = device.call_symbol("swd_flash_syscall_exec", device.SNAPSHOT, 0x20000145, 0, 0,
                                budget=max_polls * 400)
    diagnostic = struct.unpack("<I", uc.mem_read(symbols["g_last_syscall_r0"], 4))[0]
    return result, diagnostic, polls, register_reads


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("axf", type=Path)
    parser.add_argument("--unicorn-path", type=Path)
    args = parser.parse_args()
    if args.unicorn_path:
        sys.path.insert(0, str(args.unicorn_path.resolve()))
    image = read_axf(args.axf)

    halted = (ACK_OK, C_DEBUGEN | S_HALT)
    running = (ACK_OK, C_DEBUGEN)
    no_reply = (ACK_NO_REPLY, 0)
    wait = (ACK_WAIT, 0)

    transient = (running, *repeat(no_reply, 10), *repeat(wait, 300), *repeat(no_reply, 10))
    result, _, polls, register_reads = simulate(
        image, chain(transient, (halted,)), duration_ms=5)
    assert (result, polls, register_reads) == (1, len(transient) + 1, 1)

    assert simulate(image, iter((halted,)), read_ok=False) == (0, READ_FAILED, 1, 1), (
        "unreadable R0 was reported as a successful erase")
    assert simulate(image, iter((halted,)), r0=19) == (0, 19, 1, 1)

    interval_ms = 10
    expected_polls = 1 + LINK_GRACE_MS // interval_ms
    result, diag, polls, register_reads = simulate(
        image, repeat(no_reply), duration_ms=interval_ms, max_polls=expected_polls + 1,
        start_cycles=U32_MASK + 1 - interval_ms * CYCLES_PER_MS)
    assert (result, diag, register_reads) == (0, WAIT_FAILED, 0), "lost SWD link did not fail"
    assert expected_polls <= polls <= expected_polls + 1, "lost SWD link missed its deadline"

    interval_ms = 100
    expected_polls = TIMEOUT_MS // interval_ms
    for status in (wait, running):
        result, diag, polls, register_reads = simulate(
            image, repeat(status), duration_ms=interval_ms,
            start_cycles=U32_MASK - 10 * CYCLES_PER_MS, max_polls=expected_polls + 1)
        assert (result, diag, register_reads) == (0, WAIT_FAILED, 0), "deadline did not fail"
        assert expected_polls <= polls <= expected_polls + 1, "deadline used the wrong time base"

    print("PASS Flash syscall halt deadline across DWT wrap, SWD link loss, and R0 handling")


if __name__ == "__main__":
    main()
