"""Run the linked storage wipe against RAM-backed SPI/FMC (no USB, device or fleet key).

Set NX_APP_TEST_AXF to select a freshly built application AXF with symbols.
FatFs, diskio, image/selection recovery and the quota journal execute on the emulated MCU.
"""
import os
from pathlib import Path
import struct
import unittest

from test_burn_time import Firmware, read_axf

AXF = Path(os.environ.get('NX_APP_TEST_AXF', Path(__file__).resolve().parents[1] /
                          'DAPlink/MDK-ARM/GD32F10X_OBJ/DAPlink.axf'))
CHIP = 0xC817  # GD25Q128
BLOCK, CAPACITY, FAT_END = 0x10000, 0x01000000, 0x00ff0000
SELECTION, QUOTA, PAGE = 0x0803c000, 0x0803e000, 2048
WIPE_OK = '0:/system/wipe.ok'
NONCE = bytes(range(0x40, 0x60))  # Public test challenge, not a credential.
DIRS = ('0:/download', '0:/download/bin', '0:/download/firmware', '0:/download/note',
        '0:/download/name', '0:/system', '0:/update')


class WipeBoard(Firmware):
    def __init__(self, image):
        from unicorn import UC_HOOK_CODE
        super().__init__(image)
        self.flash = bytearray(CAPACITY)  # Initially dirty, including both raw banks.
        self.scans, self.erases, self.flash_reads, self.events = [], [], [], []
        self.native_scan = False
        self.fault = None
        self.uc.mem_map(0x1ffff000, 4096)
        self.uc.mem_write(0x1ffff7e8, bytes(range(12)))  # Synthetic MCU UID for the quota journal.
        self.write('FLASH_SECTOR_COUNT', struct.pack('<H', FAT_END // 512))  # C startup is bypassed.
        self.write('gd25qxx', struct.pack('<H', CHIP))
        # Start at the authorization-to-service handoff; HMAC itself is exercised by test_maintenance_auth.
        self.write('challenge', NONCE)
        self.write('wipe_accepted', b'\x01')
        for name in ('wipe_block_blank', 'GD25QXX_Erase_Block64', 'GD25QXX_ReadID', 'GD25QXX_Read',
                     'GD25QXX_Write', 'vTaskDelay', 'UI_ProgressStatus', 'vPortEnterCritical',
                     'vPortExitCritical', 'fmc_unlock', 'fmc_lock', 'fmc_flag_clear', 'fmc_page_erase',
                     'fmc_word_program', 'f_mkfs', 'f_open'):
            address = self.symbols[name] & ~1
            self.uc.hook_add(UC_HOOK_CODE, self.boundary, name, begin=address, end=address)

    def write(self, name, data):
        self.uc.mem_write(self.symbols[name], data)

    def boundary(self, uc, _addr, _size, name):
        a, b, c = (uc.reg_read(r) for r in self.arg_regs[:3])
        result = 0
        if name == 'f_mkfs':
            self.events.append('mkfs')
            return  # Observe the real FatFs implementation.
        if name == 'f_open':
            path = bytes(uc.mem_read(b, 63)).partition(b'\0')[0]
            if path == WIPE_OK.encode() and c & 2:
                self.events.append('receipt')
            return
        if name == 'wipe_block_blank':
            if self.native_scan:
                return
            # Bulk equivalent of the compiled scanner (also tested directly below).
            assert a % BLOCK == 0 and a + BLOCK <= CAPACITY, hex(a)
            result = self.flash.count(255, a, a + BLOCK) == BLOCK
            self.scans.append((a, result))
        elif name == 'GD25QXX_Erase_Block64':
            assert a % BLOCK == 0 and a + BLOCK <= CAPACITY and b > 0, (a, b)
            self.erases.append(a)
            if not (a == FAT_END and self.fault == 'erase'):
                self.flash[a:a + BLOCK] = b'\xff' * BLOCK
                if a == FAT_END and self.fault == 'readback':
                    self.flash[-1] = 0xfe  # One bit stuck in the very last block.
                result = 1
        elif name == 'GD25QXX_ReadID':
            # This second hardware ID check is made by image_store_init after formatting.
            result = 0 if self.fault == 'index' else struct.unpack('<H', uc.mem_read(self.symbols['gd25qxx'], 2))[0]
        elif name == 'GD25QXX_Read':
            assert b + c <= CAPACITY, (b, c)
            self.flash_reads.append((b, c))
            uc.mem_write(a, bytes(self.flash[b:b + c]))
        elif name == 'GD25QXX_Write':
            assert b + c <= FAT_END, (b, c)  # FatFs must not reuse the raw image tables.
            self.flash[b:b + c] = uc.mem_read(a, c)
        elif name == 'fmc_page_erase':
            assert a in (SELECTION, SELECTION + PAGE, QUOTA, QUOTA + PAGE), hex(a)
            self.events.append(('erase_page', a))
            uc.mem_write(a, b'\xff' * PAGE)
            if self.fault == 'selection' and a == SELECTION + PAGE:
                uc.mem_write(a + PAGE - 1, b'\xfe')  # FMC claimed success; final selection word is dirty.
        elif name == 'fmc_word_program':
            assert QUOTA <= a < QUOTA + 2 * PAGE and not a % 4, hex(a)
            assert uc.mem_read(a, 4) == b'\xff' * 4
            self.events.append('quota_word')
            if self.fault == 'ledger':
                result = 1  # FMC is not ready: do not write this word.
            else:
                uc.mem_write(a, struct.pack('<I', b))
        uc.reg_write(self.arg_regs[0], int(result))
        uc.reg_write(self.regs.UC_ARM_REG_PC, uc.reg_read(self.regs.UC_ARM_REG_LR))

    def wipe(self):
        return self.call_symbol('storage_wipe', budget=3_000_000)

    def path(self, text):
        address = self.SNAPSHOT + 1024
        self.uc.mem_write(address, text.encode('ascii') + b'\0')
        return address

    def read_receipt(self):
        file, out, count = self.SNAPSHOT, self.SNAPSHOT + 1200, self.SNAPSHOT + 1300
        result = self.call_symbol('f_open', file, self.path(WIPE_OK), 1, budget=100_000)
        if result == 4:  # FR_NO_FILE on the freshly formatted volume.
            return None
        assert result == 0, result
        assert self.call_symbol('f_read', file, out, 33, count, budget=100_000) == 0
        assert self.call_symbol('f_close', file) == 0
        return bytes(self.uc.mem_read(out, struct.unpack('<I', self.uc.mem_read(count, 4))[0]))


class StorageWipeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image = read_axf(AXF)

    def test_full_wipe_formats_real_fat_and_publishes_nonce_after_journal_commit(self):
        board = WipeBoard(self.image)
        self.assertEqual(board.wipe(), 0)
        # An initially dirty 16 MiB must have all 256 blocks erased and verified in order.
        blocks = list(range(0, CAPACITY, BLOCK))
        self.assertEqual(board.erases, blocks)
        self.assertEqual(board.scans, [(addr, blank) for addr in blocks for blank in (False, True)])
        self.assertEqual(board.flash[FAT_END:], b'\xff' * BLOCK)
        for bank in (FAT_END, FAT_END + 0x4000):
            self.assertIn((bank, 16), board.flash_reads)  # Both raw bank headers were rescanned after mkfs.
        self.assertEqual(board.call_symbol('image_store_valid'), 0)
        self.assertEqual(board.call_symbol('image_store_fault'), 0)
        self.assertEqual(board.call_symbol('image_store_current'), 255)
        for directory in DIRS:
            with self.subTest(directory=directory):
                self.assertEqual(board.call_symbol('f_opendir', board.SNAPSHOT, board.path(directory), budget=100_000), 0)
                self.assertEqual(board.call_symbol('f_closedir', board.SNAPSHOT), 0)
        self.assertEqual(board.uc.mem_read(SELECTION, 2 * PAGE), b'\xff' * (2 * PAGE))
        self.assertEqual(board.call_symbol('burn_quota_fault'), 0)
        self.assertIn('quota_word', board.events)
        self.assertEqual(board.events[-1], 'receipt')
        self.assertEqual(board.events.count('receipt'), 1)
        self.assertEqual(board.read_receipt(), NONCE)

    def test_geometry_or_missing_authorization_never_starts_the_wipe(self):
        board = WipeBoard(self.image)
        for chip, accepted in ((0xc818, 1), (0xc816, 1), (CHIP, 0)):
            with self.subTest(chip=hex(chip), accepted=accepted):
                board.write('gd25qxx', struct.pack('<H', chip))
                board.write('wipe_accepted', bytes([accepted]))
                self.assertNotEqual(board.wipe(), 0)
                self.assertFalse(board.scans or board.erases or board.events)

    def test_chip_erase_and_readback_faults_stop_before_format(self):
        for fault in ('erase', 'readback'):
            with self.subTest(fault=fault):
                board = WipeBoard(self.image)
                board.flash[:FAT_END] = b'\xff' * FAT_END  # Already blank blocks must not be erased again.
                board.fault = fault
                self.assertNotEqual(board.wipe(), 0)
                self.assertEqual(board.erases, [FAT_END])
                self.assertEqual(board.scans[-1], (FAT_END, False))
                self.assertFalse(board.events)  # No mkfs, MCU page changes, or attempted receipt.

    def test_recovery_gate_accepts_bad_storage_only_on_an_idle_main_screen(self):
        board = WipeBoard(self.image)
        board.uc.mem_write(QUOTA, b'\xff' * (2 * PAGE))  # Typical new board: no committed journal.
        board.call_symbol('burn_quota_init', budget=200_000)
        board.call_symbol('burn_quota_select', board.path(''))
        self.assertEqual(board.call_symbol('burn_quota_fault'), 1)  # Anonymous GET must not hide this.
        board.write('app_data', b'\x02')  # app_data.mode = main screen
        for flag in ('g_selection_dirty', 'g_selection_save_failed'):
            board.write(flag, b'\x01')
            self.assertEqual(board.call_symbol('app_fw_update_ready'), 0)
            self.assertEqual(board.call_symbol('app_storage_wipe_ready'), 1)
            board.write(flag, b'\0')
        for flag in ('time_page', 'g_programming_active', 'g_active_burns'):
            board.write(flag, b'\x01')
            self.assertEqual(board.call_symbol('app_storage_wipe_ready'), 0, flag)
            board.write(flag, b'\0')
        board.write('app_data', b'\x01')
        self.assertEqual(board.call_symbol('app_storage_wipe_ready'), 0)

    def test_mkfs_index_selection_and_journal_failures_never_emit_a_success_receipt(self):
        for fault in ('mkfs', 'index', 'selection', 'ledger'):
            with self.subTest(fault=fault):
                board = WipeBoard(self.image)
                board.fault = fault
                if fault == 'mkfs':
                    board.write('FLASH_SECTOR_COUNT', b'\0\0')  # Make real FatFs reject unusable media.
                self.assertNotEqual(board.wipe(), 0)
                self.assertIn('mkfs', board.events)
                self.assertNotIn('receipt', board.events)
                if fault in ('mkfs', 'index'):
                    self.assertEqual(board.events, ['mkfs'])  # No subsequent MCU page erase or write.
                elif fault == 'selection':
                    self.assertIn(('erase_page', SELECTION + PAGE), board.events)
                    self.assertNotIn(('erase_page', QUOTA), board.events)
                else:
                    self.assertIn('quota_word', board.events)
                if fault != 'mkfs':
                    self.assertIsNone(board.read_receipt())  # FR_NO_FILE, not an unmounted volume.

    def test_linked_blank_scanner_checks_every_byte_through_end_of_raw_region(self):
        board = WipeBoard(self.image)
        board.native_scan = True
        board.flash[FAT_END:] = b'\xff' * BLOCK
        for last, expected in ((0xff, 1), (0xfe, 0)):
            with self.subTest(last=last):
                board.flash[-1] = last
                board.flash_reads.clear()
                result = board.call_symbol('wipe_block_blank', FAT_END, board.symbols['g_ch_buf'], 4096,
                                           budget=1_000_000)
                self.assertEqual(result, expected)
                self.assertEqual(board.flash_reads, [(off, 4096) for off in range(FAT_END, CAPACITY, 4096)])


if __name__ == '__main__':
    unittest.main()
