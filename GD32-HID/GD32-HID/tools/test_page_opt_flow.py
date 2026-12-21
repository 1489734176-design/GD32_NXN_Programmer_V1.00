"""运行 AC5 链接的烧录和 OPT 流程，用合成镜像和模拟目标检查实际 SWD 调用。"""
import argparse
import runpy
import struct
import sys
from pathlib import Path


def burn(harness, image, algorithm, payload, option, ch, case, *, failed_channel=None, cycles=0, chip=None):
    """按目标地址核对页内容、尾部、读回覆盖、OPT 和成功扣次。"""
    from unicorn import UC_HOOK_CODE
    from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_PC, UC_ARM_REG_LR, UC_ARM_REG_SP

    board = harness['Firmware'](image)
    u, symbols = board.uc, board.symbols
    regs = UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3
    header = struct.unpack_from('<14I', algorithm)
    flash_base, flash_size = header[11:13]
    if chip is None:
        chip = b'MM32G0001A' if flash_size == 16384 else b'MM32SPIN0230'
    unit = 2 if chip == b'MM32G0001A' else 4
    padded = (len(payload) + unit - 1) & -unit
    extended = len(algorithm) == 68 + header[13]
    opt = struct.unpack_from('<3I', algorithm, 56) if extended else None
    enabled = case not in ('plain', 'ram_retry') and extended
    wanted = option.ljust(opt[2], b'\xff') if opt else None
    flash = bytearray(b'\xff' * flash_size)
    # 预置非擦除值，检查奇数尾字节是否带入了旧 SRAM 数据。
    ram = bytearray(b'\x33' * 8192)
    # 按实际文件角色封装，避免依赖字典的遍历顺序。
    loader, program, opt_file = b'0:/download/firmware/loader.bin', b'0:/download/bin/test.bin', b'0:/download/bin/test_opt.bin'
    files = {loader: algorithm, program: payload}
    roles = {loader: 2, program: 1, opt_file: 3}
    if case != 'missing':
        files[opt_file] = option
    # 新版通过实际封装和分块认证，旧版 AXF 仍可使用原有裸文件。
    sealed = 'sealed_open' in symbols
    if sealed:
        from publisher_seal import _seal_asset
        from test_sealed_firmware import KEY, REVISION, SLOT
        record = 0x20010100
        u.mem_write(record, struct.pack('<BBI32s32s16s26x', SLOT, 0x41 | (2 if enabled else 0),
                                        0, b'loader.bin', b'test.bin', chip))
        for path in files:
            files[path] = _seal_asset(files[path], KEY, REVISION, SLOT, roles[path] | (128 if enabled else 0))
        if case == 'corrupt':
            files[program] = files[program][:-1] + bytes([files[program][-1] ^ 1])
    u.mem_write(harness['DWT_CYCCNT'], struct.pack('<I', cycles))
    opened, verified, trace, opt_calls = {}, bytearray(len(payload)), [], []
    written = []
    tick = launched = 0
    # Only HF1 releases startup on page completion. HF2 admission is tested with the probe clock.
    startup = symbols.get('g_start_owner') if ch is not None and 'g_start_tick' not in symbols else None
    pages_started = 0
    stage_failures = 0  # 仅在第二页送入 SRAM 时模拟 WAIT，区分搬运重试和重复启动编程。
    debits = 0
    swd_mutex = 0x20010000
    swd_locked = False

    def hook(uc, address, size, name):
        """提供文件、工位身份及硬件响应，保留固件自身的地址计算和比较逻辑。"""
        nonlocal tick, launched, debits, swd_locked, pages_started, stage_failures
        a, b, c, d = (uc.reg_read(r) for r in regs)
        ret = 0
        if name == 'image_store_current_record':
            ret = record
        elif name == 'secure_device_key':
            uc.mem_write(a, KEY)
            ret = 1
        elif name == 'f_open':
            path = bytes(uc.mem_read(b, 64)).partition(b'\0')[0]
            trace.append(('open', path))
            if path not in files:
                ret = 4
            else:
                opened[a] = files[path], 0
                uc.mem_write(a + 12, struct.pack('<I', len(files[path])))
        elif name == 'f_read':
            data, pos = opened[a]
            chunk = data[pos:pos+c]
            if chunk:
                uc.mem_write(b, chunk)
            uc.mem_write(d, struct.pack('<I', len(chunk)))
            opened[a] = data, pos + len(chunk)
        elif name == 'f_lseek':
            # 按密文块偏移定位，支持前后跳转。
            data, _ = opened[a]
            opened[a] = data, b
        elif name == 'swd_write_memory':
            offset = a - header[9]
            assert 0 <= offset <= len(ram) - c
            data = bytes(uc.mem_read(b, c))
            trace.append(('stage', a, data))
            if a == header[8] and pages_started == 1 and (case == 'ram_fail' or (case == 'ram_retry' and not stage_failures)):
                stage_failures += 1
            else:
                ram[offset:offset+c] = data
                ret = 1
        elif name == 'swd_read_word':
            # 有 WAIT 且内核仍在调试暂停状态，允许按原逻辑重发一次 SRAM 数据。
            assert a == 0xE000EDF0 and stage_failures
            uc.mem_write(b, struct.pack('<I', 0x20001))
            ret = 1
        elif name == 'swd_read_memory':
            pos = a - flash_base
            trace.append(('read', a, c))
            if 0 <= pos <= flash_size-c:
                data = bytearray(flash[pos:pos+c])
                if case == 'mismatch' and pos+c == len(payload):
                    data[-1] ^= 1
                uc.mem_write(b, bytes(data))
                # 按地址统计每个有效字节，拒绝重复及越界校验。
                assert pos + c <= len(payload) and not any(verified[pos:pos+c])
                verified[pos:pos+c] = bytes([1]) * c
                ret = 1
            else:
                assert opt and a == opt[1] and opt_calls
        elif name in ('swd_flash_syscall_exec', 'swd_flash_syscall_start'):
            buf, last = struct.unpack('<II', uc.mem_read(uc.reg_read(UC_ARM_REG_SP), 8))
            trace.append(('call', name, b, c, d, buf, last))
            assert struct.unpack('<3I', uc.mem_read(a, 12)) == header[5:8]
            if ch is not None:
                assert swd_locked
            ret = 1
            if b == header[4]:
                if startup:
                    owner = uc.mem_read(startup, 1)[0]
                    assert owner == (ch + 1 if not pages_started else 0), 'wrong startup release point'
                pages_started += 1
                launched = tick
                start, pos = buf - header[9], c - flash_base
                assert buf == header[8] and 0 <= pos <= flash_size-d
                assert d % unit == 0 and d == min(header[10], padded - pos)
                assert pos % unit == 0 and 0 < d <= header[10]
                assert not any(x < pos + d and pos < y for x, y in written)
                assert ram[start:start+d] == payload[pos:pos+d].ljust(d, b'\xff')
                written.append((pos, pos + d))
                flash[pos:pos+d] = ram[start:start+d]
                if case == 'start_fail' or (ch is None and case == 'page_error'):
                    ret = 0
            elif opt and b == opt[0]:
                assert enabled and c == opt[1] and d == opt[2] and buf == header[8] and last == 0
                assert all(verified) and flash[:len(payload)] == payload and not opt_calls
                data = bytes(ram[buf-header[9]:buf-header[9]+d])
                assert data == wanted
                opt_calls.append(data)
                ret = int(case != 'opt_fail')
            else:
                assert b in header[:3]
                selected, = uc.mem_read(symbols['dap_channel'], 1)
                if b == header[2] and selected == failed_channel:
                    uc.mem_write(symbols['g_last_syscall_r0'], struct.pack('<I', 0xDEE2))
                    ret = 0
                elif b == header[2]:
                    # 只在实际收到整片擦除时清空前一轮残留数据和已写区间。
                    flash[:] = b'\xff' * flash_size
                    written.clear()
        elif name == 'swd_page_poll':
            if startup and pages_started == 1:
                assert uc.mem_read(startup, 1)[0] == ch + 1, 'peer admitted before first page halted'
            if case == 'link_loss' and pages_started == 2:
                ret = harness['PAGE_LINK_ERROR']
            elif tick-launched < 9:
                ret = harness['PAGE_RUNNING']
            else:
                uc.mem_write(a, struct.pack('<I', int(case == 'page_error')))
                ret = harness['PAGE_HALTED']
        elif name == 'xTaskGetTickCount':
            ret = tick
        elif name == 'vTaskDelay':
            tick += a
            if a > 4:
                trace.append(('power delay', a))
        elif name == 'swd_read_dp':
            uc.mem_write(b, b'\0'*4)
            ret = 1
        elif name == 'swd_last_ack':
            ret = 2 if stage_failures else 1
        elif name in ('swd_write_dp', 'swd_write_ap', 'target_connect_halt', 'swd_grab_halt_fast', 'swd_off', 'swd_set_target_state_hw'):
            ret = 1
            if name in ('target_connect_halt', 'swd_set_target_state_hw'):
                trace.append((name, a if name == 'swd_set_target_state_hw' else 0))
        elif name in ('delaymS', 'target_power'):
            trace.append((name, a, b if name == 'target_power' else 0))
        elif name == 'burn_quota_finish':
            trace.append(('finish', a))
            debits += a
        elif name in ('xQueueGenericReceive', 'xQueueGenericSend'):
            assert a == swd_mutex and swd_locked == (name == 'xQueueGenericSend')
            swd_locked = name == 'xQueueGenericReceive'
            ret = 1
        uc.reg_write(UC_ARM_REG_R0, ret)
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    boundaries = ('f_open f_read f_lseek f_close swd_write_memory swd_read_memory swd_read_word swd_flash_syscall_exec '
                  'swd_flash_syscall_start swd_page_poll swd_last_ack xTaskGetTickCount vTaskDelay delaymS '
                  'target_power target_connect_halt swd_grab_halt_fast swd_off swd_set_target_state_hw swd_set_target_reset '
                  'swd_read_dp swd_write_dp swd_write_ap burn_quota_select burn_quota_fault burn_quota_enabled '
                  'burn_quota_begin burn_quota_finish draw_main show_counts show_download_status '
                  'show_download_error UI_ProgressStatus OLED_Refresh buzzer_beep '
                  'xQueueGenericReceive xQueueGenericSend')
    if sealed:
        boundaries += ' image_store_current_record secure_device_key'
    for name in boundaries.split():
        addr = symbols[name] & ~1
        u.hook_add(UC_HOOK_CODE, hook, name, begin=addr, end=addr)
    u.mem_map(0x40010000, 0x10000)
    u.mem_write(symbols['app_data'], b'\x02\x02' + b'test.bin'.ljust(32,b'\0') + b'loader.bin'.ljust(32,b'\0') + bytes([enabled]))
    # 双路即使只执行其中一路，也要检查发生错误时能否释放 SWD 互斥锁。
    if ch is not None:
        u.mem_write(symbols['g_swd_mutex'], struct.pack('<I', swd_mutex))
    if failed_channel is not None:
        assert ch == (failed_channel ^ 1) and case == 'protected'
        board.call_symbol('channel_burn', failed_channel, budget=8_000_000)
        failed_ui = 'g_ui_state_b' if failed_channel else 'g_ui_state'
        assert u.mem_read(symbols[failed_ui], 1) == b'\x02'
        assert trace[-1] == ('target_power', failed_channel, 0)
        assert not swd_locked and not debits and not any(verified) and not opt_calls

    def run_once():
        """模拟主界面或通道任务触发一次烧录，保留目标内容和固件全局状态。"""
        if ch is None:
            u.mem_write(symbols['g_burn_done'], b'\0')
            board.call_symbol('mode4', budget=150_000_000)
        else:
            u.mem_write(symbols['g_active_burns'], b'\1')
            if startup:
                u.mem_write(startup, bytes([ch + 1]))
            board.call_symbol('channel_burn', ch, budget=150_000_000)
            assert u.mem_read(symbols['g_active_burns'], 1) == b'\0'

    run_once()
    ok = case in ('protected', 'plain', 'standard', 'ram_retry')
    assert debits == int(ok) and len(opt_calls) == int(case in ('protected', 'opt_fail')), (ch, case, debits, opt_calls)
    state = u.mem_read(symbols['g_ui_state_b' if ch == 1 else 'g_ui_state'], 1)[0]
    assert state == (3 if ok else 2), (ch, case, state)
    # 写入中断或校验失败时，禁止启动可能只写入了部分块的目标程序。
    assert trace.count(('swd_set_target_state_hw', 2)) == int(ok), ('RESET_RUN', ch, case)
    if case == 'oversize':
        assert not any(t[0] == 'call' for t in trace), 'oversize must fail before erase'
    if case == 'ram_retry':
        assert stage_failures == 1
    if case == 'ram_fail':
        assert pages_started == 1 and stage_failures == (1 if ch is None else 2)
    if case == 'link_loss':
        assert pages_started == 2 and ('target_power', ch, 0) == trace[-1]
    if case in ('page_error', 'start_fail'):
        assert pages_started == 1 and not any(verified)
    # 在同一仿真实例上重新触发，确认中断的烧录不扣次，下一次重新擦除、校验后只扣一次。
    if case in ('ram_fail', 'link_loss'):
        assert not swd_locked and written and not any(verified)
        pages_started = stage_failures = 0
        case = 'protected'
        run_once()
        assert debits == 1 and len(opt_calls) == 1 and trace.count(('swd_set_target_state_hw', 2)) == 1
        assert sum(t[0] == 'call' and t[2] == header[2] for t in trace) == 2
        state = u.mem_read(symbols['g_ui_state_b' if ch == 1 else 'g_ui_state'], 1)[0]
        assert state == 3
        ok = True
    if ok:
        assert all(verified) and flash == payload.ljust(flash_size, b'\xff'), (ch, case, len(payload))
        assert sum(end - start for start, end in written) == padded
        if startup:
            assert u.mem_read(startup, 1)[0] == 0
    assert not swd_locked
    return trace, opt_calls, debits, state


def check_order(harness, image, algorithm, ch, ordered):
    """分别核对写入和读回顺序，检查启动时刻变化能否改变页序。"""
    payload = bytes((n * 13 + n // 256) % 251 for n in range(6146))
    header = struct.unpack_from('<14I', algorithm)
    program, base = header[4], header[11]
    writes, checks = set(), set()
    for cycles in (0, 7831, 0xffffffff):
        trace, *_ = burn(harness, image, algorithm, payload, b'\x7f\x80', ch, 'plain', cycles=cycles)
        pages = tuple(t[3] - base for t in trace if t[0] == 'call' and t[2] == program)
        reads = [t[1] - base for t in trace if t[0] == 'read']
        verify = tuple(pos for pos in reads if pos % 1024 == 0)
        assert sorted(pages) == sorted(verify) == list(range(0, len(payload), 1024))
        assert reads == [start + i for start in verify for i in range(0, min(1024, len(payload) - start), 256)]
        if ordered:
            assert pages == verify == tuple(sorted(pages))
        else:
            assert pages[-1] == 0 and pages != verify and reads != sorted(reads), (ch, pages, verify)
        writes.add(pages)
        checks.add(verify)
    assert ordered or min(len(writes), len(checks)) > 1, ('fixed order', ch)


def main():
    """对输入的应用 AXF 执行各通道的完整烧录和异常回归。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('axfs', type=Path, nargs='+')
    parser.add_argument('--unicorn-path', type=Path)
    parser.add_argument('--ordered', action='store_true', help='检查关闭乱序的顺序构建')
    args = parser.parse_args()
    if args.unicorn_path:
        sys.path.insert(0, str(args.unicorn_path.resolve()))
    harness = runpy.run_path(str(Path(__file__).with_name('test_burn_time.py')))
    # 002 和 003 共用 0230 算法。标准头样本保留同一段代码，仅去掉三个 OPT 字段。
    sample = Path(__file__).with_name('algorithms')
    extended = (sample / 'MM32SPIN0230-OPT_ext.bin').read_bytes()
    standard = extended[:56] + extended[68:]
    data = bytes((n * 7) % 251 for n in range(1026))
    option = b'\x7f\x80'
    images = [harness['read_axf'](p) for p in args.axfs]
    for image in images:
        for ch in (None, 0, 1):
            check_order(harness, image, extended, ch, args.ordered)
            if 'sealed_open' in image[1]:
                burn(harness, image, extended, data, option, ch, 'corrupt')
    print('PASS write and read order, exact Flash coverage, corrupt last tag')
    for ch in (None, 0, 1):
        for case in ('protected','plain','standard','missing','mismatch','start_fail','page_error','opt_fail'):
            traces = [burn(harness, image, standard if case == 'standard' else extended, data, option, ch, case) for image in images]
            assert all(trace == traces[0] for trace in traces[1:]), (ch, case)
        print('PASS', 'single A' if ch is None else 'dual '+'AB'[ch], 'verified tail, OPT order/arguments/padding, disabled OPT and failure gates')

    g0001 = (sample / 'MM32G001-OPT_ext.bin').read_bytes()
    for image in images:
        for ch in (None, 0, 1):
            # 两种算法都检查满容量以及多一个字节的边界，错误必须发生在擦除前。
            for algo in (g0001, extended):
                capacity, = struct.unpack_from('<I', algo, 48)
                full = (data * (capacity // len(data) + 1))[:capacity]
                burn(harness, image, algo, full, option, ch, 'plain')
                burn(harness, image, algo, full + b'X', option, ch, 'oversize')
            burn(harness, image, g0001, data * 3, option, ch, 'ram_fail')
            if ch is not None:
                burn(harness, image, g0001, data * 3, option, ch, 'ram_retry')
                burn(harness, image, g0001, data * 3, option, ch, 'link_loss')
    print('PASS capacity, reject oversize before erase, RAM retry, link loss and recovery')
    g0001_data = data[:-1]
    g0001_opt = b'\x7f\x80'  # RDP halfword, padded by the programmer to the algorithm's OPT size.
    for ch in (None, 0, 1):
        # 覆盖短包、整页、跨页奇数和半字对齐边界。
        for image in images:
            for size in (1, 3, 511, 512, 1023, 1024, 1027, 3073):
                burn(harness, image, g0001, (data * 3)[:size], g0001_opt, ch, 'plain')
            for chip in (b'MM32SPIN0230', b'NX32F003TS'):
                for size in (1, 1024, 1025, 1026, 1027, 3073):
                    burn(harness, image, extended, (data * 3)[:size], option, ch, 'plain', chip=chip)
        traces = [burn(harness, image, g0001, g0001_data, g0001_opt, ch, 'protected') for image in images]
        assert all(trace == traces[0] for trace in traces[1:]), ch
    print('PASS G0001 main Flash and OPT ordering on single A and dual A/B')

    for ch in (0, 1):
        traces = [burn(harness, image, g0001, g0001_data, g0001_opt, ch, 'protected',
                       failed_channel=ch ^ 1) for image in images]
        assert all(trace == traces[0] for trace in traces[1:]), ch
    print('PASS dual G0001 erase timeout releases SWD and the other socket can burn')


if __name__ == '__main__':
    main()
