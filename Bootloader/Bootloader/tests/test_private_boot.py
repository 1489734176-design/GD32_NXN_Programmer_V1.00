"""Exercise the bootloader main() from a supplied Keil AXF, without accessing hardware.

Usage: python -B test_private_boot.py FACTORY.axf  (or --debug-disk DEBUG.axf; requires unicorn)
"""
import argparse
from pathlib import Path
import struct
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "GD32-HID/GD32-HID/tools"))
from test_burn_time import Firmware, read_axf
from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_WRITE

PIN, POWER, SOFT, FWDGT, WWDGT, LOW = (1 << bit for bit in range(26, 32))
RSTSCK, DATA8, DATA9 = 0x40021024, 0x40006C24, 0x40006C28
APP, STATE = 0x0800C000, 0x0803D800
TOKEN = (0x4D53, 0xB2AC)
BLANK, VALID = (0xFFFFFFFF, 0xFFFFFFFF), (0x2000C000, APP + 0x101)


class Boot:
    def __init__(self, image, debug_disk):
        self.debug_disk = debug_disk
        self.device = f = Firmware(image)
        self.uc = uc = f.uc
        for page in (0x40006000, 0x40007000, 0x40010000, 0x40011000, 0x40021000):
            uc.mem_map(page, 0x1000)
        uc.reg_write(f.regs.UC_ARM_REG_SP, 0x2000BFF8)
        uc.emu_start(f.symbols["__main"] | 1, f.symbols["main"] & ~1, count=200_000)
        assert uc.reg_read(f.regs.UC_ARM_REG_PC) == (f.symbols["main"] & ~1)
        self.start_regs = uc.context_save()
        self.start_ram = bytes(uc.mem_read(0x20000000, 0xC000))
        stubs = ("rcu_config", "pwr_init", "GD25QXX_Init", "OLED_Init", "led_init", "key_init",
                 "OLED_Refresh", "OLED_Clear", "OLED_ShowString", "delay_ms", "rcu_all_reset_flag_clear",
                 "f_mount", "f_stat", "sealed_update_apply", "sealed_update_finish", "iap_load_app")
        if debug_disk:
            stubs += ("nvic_config", "usbd_core_reset", "serial_string_get", "usbd_dp_pullup")
        for name in stubs:
            address = f.symbols[name] & ~1
            uc.hook_add(UC_HOOK_CODE, self.stub, name, begin=address, end=address)
        uc.hook_add(UC_HOOK_MEM_WRITE, self.reset, begin=0xE000ED0C, end=0xE000ED0F)

    def reset(self, _uc, _access, _addr, _size, value, _data):
        if value & 4:
            self.stop("reset")

    def stop(self, why):
        self.outcome = why
        self.uc.emu_stop()

    def stub(self, uc, _address, _size, name):
        f, value = self.device, 0
        r0, _, r2, _ = (uc.reg_read(reg) for reg in f.arg_regs)
        self.trace.append(name)
        if name == "rcu_all_reset_flag_clear":
            uc.mem_write(RSTSCK, bytes(4))
        elif name == "OLED_ShowString":
            self.text.append(bytes(uc.mem_read(r2, 32)).split(b"\0", 1)[0])
        elif name == "f_stat":
            value = 0 if self.staged else 4  # FR_NO_FILE
        elif name == "sealed_update_apply":
            uc.mem_write(APP, struct.pack("<II", *VALID))
            uc.mem_write(STATE, b"\xff" * 4)
        elif name == "usbd_dp_pullup":
            self.trace.append("connect" if r0 else "disconnect")
            if r0 and not self.eject:
                return self.stop("disk")
        elif name == "iap_load_app":
            return self.stop("app")
        elif name == "delay_ms" and r0 == 500 and not self.eject:
            return self.stop("stopped")
        uc.reg_write(f.arg_regs[0], value)
        uc.reg_write(f.regs.UC_ARM_REG_PC, uc.reg_read(f.regs.UC_ARM_REG_LR))

    def boot(self, cause, expected, *, token=None, vectors=VALID, pending=False, staged=False, eject=False):
        uc, f = self.uc, self.device
        self.trace, self.text, self.outcome = [], [], None
        self.staged, self.eject = staged, eject
        uc.mem_write(RSTSCK, struct.pack("<I", cause))
        if token is not None:
            for addr, word in zip((DATA8, DATA9), token):
                uc.mem_write(addr, struct.pack("<H", word))
        uc.mem_write(APP, struct.pack("<II", *vectors))
        uc.mem_write(STATE, bytes(4) if pending else b"\xff" * 4)
        uc.mem_write(0x40010808, struct.pack("<I", 2))  # SW2 held throughout, SW3 released
        uc.context_restore(self.start_regs)
        uc.mem_write(0x20000000, self.start_ram)
        if self.debug_disk:
            uc.mem_write(f.symbols["usbd_msc_eject_requested"], bytes([eject]))
        uc.emu_start(f.symbols["main"] | 1, f.STOP, count=100_000)
        assert self.outcome == expected, (cause, token, expected, self.trace, self.text)
        assert all(uc.mem_read(a, 2) == bytes(2) for a in (DATA8, DATA9))
        assert uc.mem_read(RSTSCK, 4) == bytes(4)
        assert ("connect" in self.trace) == (expected in ("disk", "reset"))
        if expected == "stopped":
            assert (b"UPDATE INCOMPLETE" if pending else b"NO VALID APP") in self.text


def check(axf, debug_disk=False):
    image = read_axf(axf)
    flash = b"".join(blob for addr, blob in image[0] if 0x08000000 <= addr < APP)
    assert (b"NXBL-PRIVATE-MSC1\0" in flash) == debug_disk, "unexpected disk capability"
    assert b"NXBL-SEALED-UPD1\0" in flash
    assert b"0:/update/DAPlink.bin\0" not in flash and b"NXBL-USB-UPD1\0" not in flash
    for symbol in ("usbd_init", "usbd_isr", "msc_class", "msc_desc", "usbd_msc_eject_requested"):
        assert (symbol in image[1]) == debug_disk, (symbol, debug_disk)
    b = Boot(image, debug_disk)
    for cause in (0, PIN, POWER, FWDGT, WWDGT, LOW, SOFT | PIN, SOFT | POWER, SOFT | FWDGT):
        b.boot(cause, "app", token=TOKEN)
        b.boot(SOFT, "app")  # retained words from a rejected request must not work
    for token in ((0, 0), (TOKEN[0], 0), (0, TOKEN[1]), TOKEN[::-1]):
        b.boot(SOFT, "app", token=token)
    b.boot(SOFT, "disk" if debug_disk else "app", token=TOKEN)
    assert ("f_mount" not in b.trace) == debug_disk
    b.boot(SOFT, "app")
    for vector in (BLANK, (0x2000BFFF, APP + 1), (VALID[0], APP), (VALID[0], 0x0803D001)):
        b.boot(SOFT, "stopped", token=TOKEN, vectors=vector)
    b.boot(SOFT, "stopped", token=TOKEN, pending=True)
    b.boot(POWER, "app", vectors=BLANK, pending=True, staged=True)
    assert "sealed_update_finish" in b.trace
    if debug_disk:
        b.boot(SOFT, "reset", token=TOKEN, eject=True)
        assert b.trace.index("connect") < b.trace.index("disconnect", b.trace.index("connect") + 1)
    b.boot(SOFT, "app", staged=True)
    assert "sealed_update_finish" in b.trace
    # Exercise the linked sealed-updater gate on both targets using an unpaired
    # AXF, not a factory key. No option status can turn a missing pair valid.
    f = b.device
    f.uc.mem_map(0x40022000, 0x1000)
    for options, error in ((0, 6), (1, 7), (2, 8), (3, 7)):  # RDP off, OBERR, no key, OBERR
        f.uc.mem_write(0x4002201C, struct.pack('<I', options))
        assert f.call_symbol('read_fleet_key', f.SNAPSHOT) == error


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("axf", type=Path)
    parser.add_argument("--debug-disk", action="store_true", help="expect the authenticated debug disk")
    args = parser.parse_args()
    check(args.axf, args.debug_disk)
    print("Boot entry, sealed retry and disk policy passed:", "debug" if args.debug_disk else "factory")
