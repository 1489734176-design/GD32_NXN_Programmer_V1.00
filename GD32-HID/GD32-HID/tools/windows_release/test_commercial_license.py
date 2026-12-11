from contextlib import redirect_stderr
from datetime import date
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import _tampered_license, parse_args
from fleet_binding import create_pair, load_fleet, restore_pair, store_fleet
from issue_license import issue
from license_core import (LicenseError, fleet_code, machine_code_for, make_payload, read_public_key,
                          verify_license)
from release_policy import LICENSE_PUBLIC_MODULE, REQUIRED, check_names

MACHINE = machine_code_for('12345678-1234-1234-1234-123456789abc')
FLEET = fleet_code(bytes(range(32)))
NOW = date(2026, 1, 5)
OPENSSL = shutil.which('openssl')
CODE = b'NXBL-SEALED-UPD1\0' b'0:/update/DAPlink.nxu\0' b'0:/update/result.txt\0'


class PolicyTests(unittest.TestCase):
    def test_commercial_requires_only_its_own_build_inputs(self):
        flags = ['--license-public-key', 'public.pem', '--smoke-license', 'dummy.nxlic',
                 '--smoke-fleet-key', 'dummy.key']
        self.assertEqual(parse_args(['--role', 'commercial', *flags])[1], ['commercial'])
        self.assertEqual(parse_args(['--reuse-bootloader', 'private.bin'])[1], ['full', 'customer'])
        for invalid in (['--role', 'commercial'],
                        ['--role', 'commercial', '--reuse-bootloader', 'private.bin', *flags],
                        ['--role', 'customer', *flags], ['--role', 'full', '--reuse-bootloader', 'private.bin', *flags]):
            with self.subTest(invalid=invalid), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parse_args(invalid)

    def test_forbidden_private_and_cross_edition_modules(self):
        self.assertLessEqual({'daplink_manager', 'remote_image_device', 'publisher_seal', LICENSE_PUBLIC_MODULE},
                             REQUIRED['commercial'])
        check_names(REQUIRED['commercial'], 'commercial')
        for name in ('_nx_release_seal.pyc', 'pkg.full_writer', 'remote_image_server.py', 'publisher_wipe',
                     'firmware_upload_dialog', 'remote_image_client', 'remote_image_dialog', 'boot_logo.bin',
                     'nx-bootloader-isolated.bin'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                check_names([name], 'commercial')
        for role in REQUIRED:
            for name in ('issue_license', 'path/ISSUE_LICENSE.pyc', 'cached.nxlic', 'cache.dpapi', 'issuer.pem'):
                with self.subTest(role=role, name=name), self.assertRaises(ValueError):
                    check_names([name], role)
        for role in ('full', 'customer'):
            with self.assertRaises(ValueError):
                check_names([LICENSE_PUBLIC_MODULE], role)

    def test_pair_generation_is_unique_and_never_reuses_a_paired_input(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        template, first, second = (root / f'{name}.bin' for name in ('template', 'private-a', 'private-b'))
        template.write_bytes(CODE)
        a, b = create_pair(template, first), create_pair(template, second)
        self.assertNotEqual(fleet_code(a), fleet_code(b))
        self.assertEqual(restore_pair(first), a)
        with self.assertRaises(FileExistsError):
            create_pair(template, first)
        self.assertEqual(restore_pair(first), a)
        with self.assertRaises(ValueError):
            create_pair(first, root / 'wrong.bin')
        template.write_bytes(CODE + b'NXBL-PRIVATE-MSC1\0')
        with self.assertRaises(ValueError):
            create_pair(template, root / 'wrong.bin')
        self.assertFalse((root / 'wrong.bin').exists())

    def test_schema_rejects_bad_fingerprints_and_reversed_dates(self):
        with self.assertRaises(ValueError):
            make_payload(MACHINE, 'unknown', '1' * 32, '2026-01-02', None)
        with self.assertRaises(ValueError):
            make_payload(MACHINE, FLEET, '1' * 32, '2026-01-06', '2026-01-04')

    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI')
    def test_local_cache_is_dpapi_protected_and_corruption_fails_closed(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'key.dpapi'
        key = bytes(range(32))
        with self.assertRaisesRegex(LicenseError, '^fleet_missing$'):
            load_fleet(path)
        store_fleet(path, key)
        self.assertNotIn(key, path.read_bytes())
        self.assertEqual(load_fleet(path), key)
        path.write_bytes(b'not a DPAPI blob')
        with self.assertRaisesRegex(LicenseError, '^fleet_file$'):
            load_fleet(path)


@unittest.skipUnless(os.name == 'nt' and OPENSSL, 'OpenSSL issuer + Windows CNG verifier')
class SignedLicenseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.priv, cls.pub = cls.root / 'temp-private.pem', cls.root / 'public.pem'
        for private in (cls.priv, cls.root / 'wrong-private.pem'):
            subprocess.run([OPENSSL, 'genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:3072',
                            '-out', private], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run([OPENSSL, 'pkey', '-in', cls.priv, '-pubout', '-out', cls.pub], check=True)
        cls.modulus = read_public_key(cls.pub)
        license_path = cls.root / 'fixture.nxlic'
        cls.license_id = issue(cls.priv, cls.pub, MACHINE, FLEET, '2026-01-02', '2026-01-05', license_path, OPENSSL)
        cls.raw = license_path.read_bytes()

    def test_cng_accepts_only_bound_entitlement_in_utc_window(self):
        self.assertEqual(verify_license(self.raw, self.modulus, MACHINE, FLEET, today=NOW)['license_id'],
                         self.license_id)
        cases = [('machine', self.raw, 'F' * 64, FLEET, NOW),
                 ('fleet', self.raw, MACHINE, 'E' * 64, NOW),
                 ('signature', _tampered_license(self.raw), MACHINE, FLEET, NOW),
                 ('not_yet', self.raw, MACHINE, FLEET, date(2026, 1, 1)),
                 ('expired', self.raw, MACHINE, FLEET, date(2026, 1, 6)),
                 ('format', self.raw + b'extra', MACHINE, FLEET, NOW),
                 ('format', self.raw * 12, MACHINE, FLEET, NOW)]
        for reason, raw, machine, fleet, day in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(LicenseError, '^' + reason + '$'):
                verify_license(raw, self.modulus, machine, fleet, today=day)

    def test_issuer_never_emits_license_with_wrong_key_and_public_input_cannot_be_private(self):
        bad = self.root / 'should-not-exist.nxlic'
        with self.assertRaisesRegex(LicenseError, '^signature$'):
            issue(self.root / 'wrong-private.pem', self.pub, MACHINE, FLEET, '2026-01-02', None, bad, OPENSSL)
        self.assertFalse(bad.exists())
        with self.assertRaisesRegex(ValueError, 'not a private key'):
            read_public_key(self.priv)


if __name__ == '__main__':
    unittest.main()
