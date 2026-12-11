"""Exercise disk and storage-wipe authorization in the linked app with a fixture key."""
import hmac
import os
from pathlib import Path
import struct
import unittest

from test_burn_time import Firmware, read_axf
from unicorn import UC_HOOK_CODE

AXF = Path(os.environ.get('NX_APP_TEST_AXF', Path(__file__).resolve().parents[1] /
                          'DAPlink/MDK-ARM/GD32F10X_OBJ/DAPlink.axf'))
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

    def challenge(self, domain=DOMAIN):
        self.assertEqual(self.f.call_symbol('maintenance_challenge', self.f.SNAPSHOT), 1)
        return hmac.digest(KEY, domain + bytes(self.uc.mem_read(self.f.SNAPSHOT, 32)), 'sha256')

    def authorize(self, proof, *, wipe=False):
        self.uc.mem_write(self.f.SNAPSHOT, proof)
        symbol = 'maintenance_authorize_wipe' if wipe else 'maintenance_authorize'
        return self.f.call_symbol(symbol, self.f.SNAPSHOT, budget=100_000)

    def test_storage_wipe_has_separate_domain_and_consumes_counter_once(self):
        wipe_domain = b'NX Writer storage wipe v1'
        self.assertEqual(self.authorize(self.challenge(DOMAIN), wipe=True), 0)
        self.assertEqual(self.authorize(self.challenge(wipe_domain)), 0)
        self.assertEqual(self.uc.mem_read(LOG, 8), b'\xff' * 8)
        proof = self.challenge(wipe_domain)
        self.assertEqual(self.authorize(proof, wipe=True), 1)
        self.assertEqual(self.authorize(proof, wipe=True), 0)
        self.assertEqual(self.uc.mem_read(LOG, 8), struct.pack('<II', 1, 0xfffffffe))

    def test_receipt_survives_expected_disconnect_only_for_accepted_wipe(self):
        receipt = lambda: self.f.call_symbol('maintenance_wipe_receipt')
        self.assertEqual(receipt(), 0)
        proof = self.challenge(b'NX Writer storage wipe v1')
        nonce = bytes(self.uc.mem_read(self.f.SNAPSHOT, 32))
        self.assertEqual(receipt(), 0)
        self.assertEqual(self.authorize(proof, wipe=True), 1)
        self.f.call_symbol('maintenance_invalidate')  # USB disconnect before formatting
        self.assertEqual(self.uc.mem_read(receipt(), 32), nonce)
        self.challenge()
        self.assertEqual(receipt(), 0)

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
