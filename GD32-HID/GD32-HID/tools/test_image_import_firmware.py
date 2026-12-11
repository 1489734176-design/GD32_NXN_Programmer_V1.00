"""Exercise the shipped ARM image-import path in Unicorn; no device or production keys.

Set NX_APP_TEST_AXF to a fresh, symbol-bearing Keil application AXF. Real FatFs,
SHA-256, sealed validation, bank writer and USB dispatcher run on RAM-backed flash.
"""
import hashlib
import os
from pathlib import Path
import struct
import unittest

from image_tool import bank_crc, build_bank, empty_record, pack_record
from publisher_seal import _seal_asset
from test_burn_time import read_axf
from test_storage_wipe_firmware import AXF, WipeBoard

A, B = 0xff0000, 0xff4000
SLOT = 36  # The selected 112-byte record crosses the first 4 KiB sector boundary.
PROGRAM = '0:/download/bin/test.bin'
ALGO = '0:/download/firmware/test.bin'
OPT = '0:/download/bin/test_opt.bin'
STAGE = '0:/download/stg.dat'
SAMPLE = bytes(range(251)) * 5
TEST_KEY = bytes(range(32))  # Public test vector. Never read the paired bootloader.
REV = bytes(range(16))


class ImportBoard(WipeBoard):
    def __init__(self, image):
        from unicorn import UC_HOOK_CODE
        super().__init__(image)
        assert self.wipe() == 0  # The existing fixture creates a real, empty FatFs volume.
        self.trace, self.raw_writes, self.replies, self.wakes = [], [], [], []
        self.inject = None
        for name in ('GD25QXX_Erase_Sector', 'GD25QXX_Write_NoCheck', 'secure_device_key',
                     'f_read', 'f_close', 'image_validate_record', 'selection_store_save',
                     'burn_quota_select', 'usbd_ep_send', 'usbd_ep_recev', 'vTaskNotifyGiveFromISR',
                     'OLED_Clear', 'LCD_Fill', 'LCD_BlitMonoColor', 'UI_TextColor', 'draw_main'):
            at = self.symbols[name] & ~1
            self.uc.hook_add(UC_HOOK_CODE, self.edge, name, begin=at, end=at)

    def boundary(self, uc, address, size, name):
        # The parent handles physical SPI, FMC and tick calls, including the initial format.
        if hasattr(self, 'trace'):
            if name == 'vTaskDelay':
                self.trace.append(('delay', uc.reg_read(self.arg_regs[0])))
                if self.inject == 'stop-at-delay':
                    uc.emu_stop()
                    return
            elif name == 'GD25QXX_ReadID':
                self.trace.append('index')
            elif name == 'f_open':
                ptr = uc.reg_read(self.arg_regs[1])
                self.trace.append(('open', bytes(uc.mem_read(ptr, 64)).split(b'\0')[0]))
        super().boundary(uc, address, size, name)

    def edge(self, uc, _addr, _size, name):
        a, b, c, d = (uc.reg_read(r) for r in self.arg_regs)
        result = 0
        if name == 'GD25QXX_Erase_Sector':
            addr = a * 4096
            assert A <= addr <= B + 8192
            self.flash[addr:addr + 4096] = b'\xff' * 4096
        elif name == 'GD25QXX_Write_NoCheck':
            assert A <= b <= B + 8192 and 0 < c <= 4096
            self.raw_writes.append((b, c))
            if self.inject == 'torn' and c < 4096:
                c -= 4  # Last CRC word did not reach the inactive bank.
            data = uc.mem_read(a, c)
            self.flash[b:b + c] = bytes(x & y for x, y in zip(self.flash[b:b + c], data))
        elif name == 'secure_device_key':
            uc.mem_write(a, TEST_KEY)
            result = 1
        elif name == 'f_read':
            if self.inject != 'short-read':
                return  # Execute real FatFs.
            uc.mem_write(d, struct.pack('<I', c - 1))
        elif name == 'f_close':
            self.trace.append('close')
            if self.inject != 'close-error':
                return
            result = 1  # FR_DISK_ERR
        elif name == 'image_validate_record':
            self.trace.append('validate')
            return  # Execute real HMAC, decryption, algorithm checks and SUM32.
        elif name == 'burn_quota_select':
            self.trace.append('quota')
            result = 2 if self.inject == 'quota-fault' else 0
        elif name == 'selection_store_save':
            self.trace.append('save')
            result = 1
        elif name == 'usbd_ep_send':
            assert b == 0x82
            self.replies.append(bytes(uc.mem_read(c, d)))
        elif name == 'vTaskNotifyGiveFromISR':
            self.wakes.append((a, self.value('file_request_pending', 1), self.value('file_request_length', 2)))
            uc.mem_write(b, struct.pack('<I', 1))  # A sleeping main task was woken.
        elif name != 'usbd_ep_recev':
            self.trace.append(name)  # Display sink: no physical panel access.
        uc.reg_write(self.arg_regs[0], result)
        uc.reg_write(self.regs.UC_ARM_REG_PC, uc.reg_read(self.regs.UC_ARM_REG_LR))

    def value(self, name, size=4):
        return int.from_bytes(self.uc.mem_read(self.symbols[name], size), 'little')

    def put(self, path, data):
        file, work, count = self.SNAPSHOT, self.SNAPSHOT + 1536, self.SNAPSHOT + 1200
        assert self.call_symbol('f_open', file, self.path(path), 0x0a, budget=150_000) == 0
        for off in range(0, len(data), 4096):
            chunk = data[off:off + 4096]
            self.uc.mem_write(work, chunk)
            assert self.call_symbol('f_write', file, work, len(chunk), count, budget=150_000) == 0
            assert int.from_bytes(self.uc.mem_read(count, 4), 'little') == len(chunk)
        assert self.call_symbol('f_close', file, budget=150_000) == 0

    def service(self):
        self.replies.clear()
        self.call_symbol('custombulk_file_service', self.symbols['usb_hid'], budget=25_000_000)
        assert len(self.replies) == 1
        self.call_symbol('custombulk_data_in', self.symbols['usb_hid'], 2)  # Host took the reply.
        return self.replies[0]

    def request(self, packet):
        self.write('cb_handler', packet)  # rx_buf starts the handler.
        self.write('file_request_length', struct.pack('<H', len(packet)))
        self.write('file_request_pending', b'\1')
        return self.service()

    def stage(self, damage=None):
        records = [empty_record(i) for i in range(100)]
        old = build_bank(5, 255, records)
        self.flash[A:A + len(old)] = old
        self.call_symbol('image_store_init', budget=1_000_000)
        records[SLOT] = pack_record(SLOT, 0x47, sum(SAMPLE), 'test.bin', 'test.bin', 'TEST', '')
        bank = build_bank(6, SLOT, records)
        algo = struct.pack('<17I', *([0] * 13), 4, 1, 1, 2) + bytes(4)
        for path, plain, role in ((PROGRAM, SAMPLE, 1), (ALGO, algo, 2), (OPT, b'\x00\xff', 3)):
            asset = _seal_asset(plain, TEST_KEY, REV, SLOT, role | 0x80)
            if path == damage:
                asset = asset[:-1] + bytes([asset[-1] ^ 1])
            self.put(path, asset)
        self.put(STAGE, bank)
        self.trace.clear()
        self.flash_reads.clear()
        return old, bank, b'\x10' + struct.pack('<II', 5, bank_crc(bank))


class ImportFirmwareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image = read_axf(Path(os.environ.get('NX_APP_TEST_AXF', AXF)))
        if 'image_commit_and_apply' not in cls.image[1]:
            raise unittest.SkipTest('provide a fresh import-capable NX_APP_TEST_AXF')

    def setUp(self):
        self.b = ImportBoard(self.image)

    def test_usb_out_publishes_then_notifies_and_defers_work(self):
        b = self.b
        # Synthetic usb_dev: all aligned uint16_t fields (including EP2 xfer_count) are one.
        dev = b.SNAPSHOT
        b.uc.mem_write(dev, b'\1\0' * 256)
        handle = 0x20000080
        b.write('RunTask_Handler', struct.pack('<I', handle))
        b.write('cb_handler', b'\x0f')
        b.call_symbol('custombulk_data_out', dev, 2)
        self.assertEqual(b.wakes, [(handle, 1, 1)])
        self.assertFalse(b.replies or b.trace)
        self.assertTrue(int.from_bytes(b.uc.mem_read(0xe000ed04, 4), 'little') & (1 << 28))  # PendSV
        info = b.service()
        self.assertEqual((len(info), info[0], info[9] & 3), (10, 0, 3))
        b.write('g_programming_active', b'\1')
        b.call_symbol('custombulk_data_out', dev, 2)
        self.assertEqual(b.replies[-1], b'\x02')  # IRQ BUSY, no new queued work.
        self.assertEqual((len(b.wakes), b.value('file_request_pending', 1)), (1, 0))

    def test_digest_reads_physical_bytes_and_wire_length(self):
        b = self.b
        # Exactly the max physical file: 100 KiB of program, header and 200 tags.
        blob = _seal_asset(bytes(range(256)) * 400, TEST_KEY, REV, SLOT, 1)
        self.assertEqual(len(blob), 105626)
        b.put(PROGRAM, blob)
        b.trace.clear()
        reply = b.request(b'\x22' + PROGRAM.encode())
        self.assertEqual(reply, b'\0' + struct.pack('<I', len(blob)) + hashlib.sha256(blob).digest())
        self.assertEqual(b.trace, [('open', PROGRAM.encode()), 'close'])
        self.assertFalse(b.raw_writes)

    def test_digest_refuses_busy_bad_path_size_short_read_and_close_error(self):
        b = self.b
        packet = b'\x22' + ALGO.encode()
        for path in (b'', b'0:/system/boot_logo.bin', b'0:/download/bin/../x.bin',
                     b'0:/download/bin/x.bin\0y.bin', b'0:/download/bin/\xff.bin', b'0:/download/bin/x.bin.'):
            self.assertEqual(b.request(b'\x22' + path), b'\x01')
        self.assertFalse(b.trace)  # Rejected before opening any file.
        for bad in (b'NXS4', bytes(100), b'NXS4' + bytes(105623)):
            b.put(ALGO, bad)
            self.assertEqual(b.request(packet), b'\x01')
        b.put(ALGO, _seal_asset(bytes(100), TEST_KEY, REV, SLOT, 2))
        self.assertEqual(b.request(b'\x05' + ALGO.encode())[0], 0)  # OPEN_READ
        self.assertEqual(b.request(packet), b'\x02')
        self.assertEqual(b.request(b'\x04'), b'\0')
        for fault in ('short-read', 'close-error'):
            b.inject = fault
            self.assertEqual(b.request(packet), b'\x01')  # No partial digest on error.

    def test_commit_checks_once_then_uses_exact_readback_and_computed_sum(self):
        b = self.b
        old, bank, cmd = b.stage()
        self.assertEqual(b.request(cmd), b'\0\0' + struct.pack('<IBI', 6, SLOT, bank_crc(bank)))
        self.assertEqual(b.trace.count('validate'), 1)
        self.assertIn('quota', b.trace)
        self.assertIn('save', b.trace)
        self.assertEqual(b.value('g_program_checksum'), sum(SAMPLE))
        self.assertEqual(b.value('g_image_rdp', 1), 1)
        self.assertEqual(b.raw_writes, [(B, 4096), (B + 4096, 4096), (B + 8192, 3028)])
        self.assertEqual(b.flash[A:A + len(old)], old)
        self.assertEqual(b.flash[B:B + len(bank)], bank)
        self.assertFalse(any(A <= addr < B for addr, _ in b.flash_reads))
        # An ordinary later apply is never entitled to the preceding command's check.
        b.put(PROGRAM, b'not sealed')
        self.assertNotEqual(b.call_symbol('image_apply', SLOT, budget=2_000_000), 0)

    def test_tampered_assets_and_bad_stage_do_not_write_either_bank(self):
        b = self.b
        for damaged in (PROGRAM, ALGO, OPT):
            with self.subTest(damaged=damaged):
                _, _, cmd = b.stage(damaged)
                self.assertEqual(b.request(cmd), b'\x01\x07')
                self.assertFalse(b.raw_writes)
        _, bank, cmd = b.stage()
        self.assertEqual(b.request(b'\x10' + struct.pack('<II', 4, bank_crc(bank))), b'\x01\x03')
        self.assertEqual(b.request(cmd[:-1] + bytes([cmd[-1] ^ 1])), b'\x01\x01')
        self.assertFalse(b.raw_writes)

    def test_torn_index_retains_old_bank_on_recovery(self):
        b = self.b
        old, _, cmd = b.stage()
        b.inject = 'torn'
        self.assertEqual(b.request(cmd), b'\x01\x04')
        b.call_symbol('image_store_init', budget=2_000_000)
        self.assertEqual(b.call_symbol('image_store_seq'), 5)
        self.assertEqual(b.call_symbol('image_store_current'), 255)
        self.assertEqual(b.flash[A:A + len(old)], old)

    def test_quota_failure_is_still_reported_as_apply_error(self):
        b = self.b
        _, _, cmd = b.stage()
        b.inject = 'quota-fault'
        self.assertEqual(b.request(cmd)[:2], b'\0\x86')  # Bank committed; apply returned IMG_ERR_QUOTA.

    def test_splash_is_drawn_during_restoration_without_blocking_delay(self):
        b = self.b
        # Two visible pixels of RLE plus one caption row, in the real NXN1 encoding.
        logo = struct.pack('<4s6H16H', b'NXN1', 1, 2, 1, 8, 1, 1, *range(16)) + b'\x11\xa5'
        b.put('0:/system/boot_logo.bin', logo)
        b.trace.clear()
        b.call_symbol('start_page', budget=3_000_000)
        events = [e for e in b.trace if e in ('LCD_Fill', 'LCD_BlitMonoColor', 'index', 'draw_main')]
        self.assertEqual(events, ['LCD_Fill', 'LCD_BlitMonoColor', 'index', 'draw_main'])
        self.assertFalse(any(isinstance(e, tuple) and e[0] == 'delay' for e in b.trace))
        # No 120-tick self-test; go straight to the normal activity LED cadence.
        b.inject = 'stop-at-delay'
        b.call_symbol('led_task', 0, stop=b.symbols['vTaskDelay'] & ~1)
        self.assertEqual(b.trace[-1], ('delay', 100))


if __name__ == '__main__':
    unittest.main()
