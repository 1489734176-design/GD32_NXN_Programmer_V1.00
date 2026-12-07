"""Exercise private disk authorization in the linked application with a fixture key."""
import hmac
from pathlib import Path
import struct
import unittest

from test_burn_time import Firmware, read_axf
from unicorn import UC_HOOK_CODE

AXF = Path(__file__).resolve().parents[1] / 'DAPlink/MDK-ARM/GD32F10X_OBJ/DAPlink.axf'
KEY = bytes(range(32))
DOMAIN = b'NX Writer maintenance disk v1'
LOG = 0x0803F000
PAGE = 2048


class AuthorizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image = read_axf(AXF)

    def setUp(self):
        self.f = Firmware(self.image)
        self.tick, self.paired = 50, True
        self.uc = self.f.uc
        self.uc.mem_write(LOG, b'\xff' * (2 * PAGE))
        for name in ('secure_image_ready', 'secure_device_key', 'burn_quota_device_id', 'xTaskGetTickCount',
                     'vPortEnterCritical', 'vPortExitCritical', 'fmc_unlock', 'fmc_lock', 'fmc_flag_clear',
                     'fmc_page_erase', 'fmc_word_program'):
            address = self.f.symbols[name] & ~1
            self.uc.hook_add(UC_HOOK_CODE, self.peripheral, name, begin=address, end=address)

    def peripheral(self, uc, _address, _size, name):
        args, result = self.f.arg_regs, 0
        addr = uc.reg_read(args[0])
        if name == 'xTaskGetTickCount':
            result = self.tick
        elif name in ('secure_image_ready', 'secure_device_key'):
            result = int(self.paired)
            if self.paired and name == 'secure_device_key':
                uc.mem_write(addr, KEY)
        elif name == 'burn_quota_device_id':
            uc.mem_write(addr, bytes(range(12)))
        elif name == 'fmc_word_program':
            self.assertTrue(LOG <= addr <= LOG + 2 * PAGE - 4)
            self.assertEqual(uc.mem_read(addr, 4), b'\xff' * 4)
            uc.mem_write(addr, struct.pack('<I', uc.reg_read(args[1])))
        elif name == 'fmc_page_erase':
            self.assertIn(addr, (LOG, LOG + PAGE))
            uc.mem_write(addr, b'\xff' * PAGE)
        uc.reg_write(args[0], result)
        uc.reg_write(self.f.regs.UC_ARM_REG_PC, uc.reg_read(self.f.regs.UC_ARM_REG_LR))

    def challenge(self):
        self.assertEqual(self.f.call_symbol('maintenance_challenge', self.f.SNAPSHOT), 1)
        return hmac.digest(KEY, DOMAIN + bytes(self.uc.mem_read(self.f.SNAPSHOT, 32)), 'sha256')

    def authorize(self, proof):
        self.uc.mem_write(self.f.SNAPSHOT, proof)
        return self.f.call_symbol('maintenance_authorize', self.f.SNAPSHOT, budget=100_000)

    def test_unpaired_or_changed_provisioning(self):
        proof = self.challenge()
        self.paired = False
        self.assertEqual(self.authorize(proof), 0)
        self.assertEqual(self.f.call_symbol('maintenance_challenge', self.f.SNAPSHOT), 0)
        self.assertEqual(self.uc.mem_read(LOG, 8), b'\xff' * 8)

    def test_bad_expired_and_reset_sessions_do_not_commit(self):
        proof = self.challenge()
        self.assertEqual(self.authorize(bytes(32)), 0)
        self.assertEqual(self.authorize(proof), 0)
        proof = self.challenge()
        self.tick += 10000
        self.assertEqual(self.authorize(proof), 0)
        proof = self.challenge()
        self.f.call_symbol('custombulk_reset')
        self.assertEqual(self.authorize(proof), 0)
        self.assertEqual(self.uc.mem_read(LOG, 2 * PAGE), b'\xff' * (2 * PAGE))

    def test_accepted_once_and_generation_survives_restart(self):
        proof = self.challenge()
        self.tick += 9999
        self.assertEqual(self.authorize(proof), 1)
        self.assertEqual(self.authorize(proof), 0)
        record = struct.pack('<II', 1, 0xfffffffe)
        self.assertEqual(self.uc.mem_read(LOG, 8), record)
        self.setUp()
        self.uc.mem_write(LOG, record)
        self.assertNotEqual(self.challenge(), proof)
        self.assertEqual(self.authorize(proof), 0)
        self.assertEqual(self.authorize(self.challenge()), 1)
        self.assertEqual(self.uc.mem_read(LOG + 8, 8), struct.pack('<II', 2, 0xfffffffd))

    def test_journal_rollover_keeps_last_accepted_generation(self):
        page = b''.join(struct.pack('<II', n, ~n & 0xffffffff) for n in range(257, 513))
        self.uc.mem_write(LOG, page)
        self.uc.mem_write(LOG + PAGE, bytes(PAGE))
        self.assertEqual(self.authorize(self.challenge()), 1)
        self.assertEqual(self.uc.mem_read(LOG, PAGE), page)
        self.assertEqual(self.uc.mem_read(LOG + PAGE, 8), struct.pack('<II', 513, 0xfffffdfe))


if __name__ == '__main__':
    unittest.main()
