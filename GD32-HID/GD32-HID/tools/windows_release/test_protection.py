import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import ModuleType

from build import parse_args
import release_policy as policy


class ProtectionTests(unittest.TestCase):
    def test_build_resources_only_for_expected_roles(self):
        from build import TOOLS
        from native_build import resource_files
        full = resource_files(TOOLS, 'full', self.key)
        self.assertEqual(full['fleet'], self.key)
        self.assertIn('boot_logo.bin', full)
        self.assertIn('chip_config.json', full)
        self.assertNotIn('nxn_brand.png', full)
        self.assertEqual(resource_files(TOOLS, 'nodisk', self.key), full)
        self.assertNotIn('fleet', resource_files(TOOLS, 'commercial', None))
        for role, key in [('customer', self.key), ('commercial', self.key), ('nodisk', None)]:
            with self.assertRaises(ValueError):
                resource_files(TOOLS, role, key)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key = bytes(range(32))
        self.algorithm = bytes(52) + (16).to_bytes(4, 'little') + bytes(range(16))
        self.files = {'chip_config.json': b'{"sample": {}}', 'algorithms/MM32G001-OPT_ext.bin': self.algorithm}

    def test_resource_roundtrip_randomization_and_authentication(self):
        import writer_resources as vault
        raw = vault.pack_resources(self.files, self.key, 'nodisk')
        self.assertNotEqual(raw, vault.pack_resources(self.files, self.key, 'nodisk'))
        for name, data in self.files.items():
            self.assertNotIn(name.encode(), raw)
            self.assertNotIn(data, raw)
        self.assertEqual(vault.unpack_resources(raw, self.key, 'nodisk'), self.files)
        for damaged in (raw[:-1], raw + b'x', b'!', *(raw[:i] + bytes([raw[i] ^ 1]) + raw[i+1:] for i in (0, 8, 20, len(raw)-1))):
            with self.assertRaises(ValueError):
                vault.unpack_resources(damaged, self.key, 'nodisk')
        with self.assertRaises(ValueError):
            vault.unpack_resources(raw, self.key, 'full')
        with self.assertRaises(ValueError):
            vault.unpack_resources(raw, self.key[::-1], 'nodisk')
        for key in (b'bad', bytes(16), bytes(24)):
            with self.assertRaises(ValueError):
                vault.pack_resources(self.files, key, 'nodisk')

    def test_frozen_consumers_never_fall_back_to_plaintext(self):
        import writer_resources as vault
        from local_program import LoadedProgram
        from opt_config import OptConfig
        from publisher_secret import load_sealing_key
        from publisher_wipe import _read_logo, LOGO
        mod = ModuleType('_nx_asset_key')
        mod.resource_key, mod.EDITION = lambda: self.key, 'full'
        self.files['boot_logo.bin'] = LOGO.read_bytes()
        self.files['fleet'] = self.key[::-1]
        bundle = self.root / 'nx.assets'
        bundle.write_bytes(vault.pack_resources(self.files, self.key, 'full'))
        with (patch.dict(sys.modules, {mod.__name__: mod}), patch.object(sys, 'frozen', True, create=True),
              patch.object(sys, '_MEIPASS', str(self.root), create=True)):
            self.assertEqual(OptConfig().get_chip_models(), ['sample'])
            image = LoadedProgram('a.bin', b'123').as_remote_image(1, 'MM32G0001A', '', False, False, 0, None)
            self.assertEqual(image.algorithm, self.algorithm)
            self.assertEqual(load_sealing_key(), self.key[::-1])
            self.assertEqual(_read_logo(), self.files['boot_logo.bin'])
            self.assertEqual(list(self.root.iterdir()), [bundle])
            bundle.write_bytes(b'damaged')
            with self.assertRaises(ValueError):
                OptConfig()
            with self.assertRaises(ValueError):
                load_sealing_key()

    def test_writer_archives_reject_raw_resources_and_legacy_keys(self):
        for role in ('full', 'nodisk', 'commercial', 'customer'):
            for item in ('chip_config.json', 'nested/algorithms/a.bin', 'boot_logo.bin', '_nx_release_seal.pyc'):
                with self.subTest(item=item, role=role), self.assertRaises(ValueError):
                    policy.check_names([item], role)
        for name in ('publisher_disk.pyd', 'nested/publisher_disk.pyc', 'license_activation', 'issue_license'):
            with self.assertRaises(ValueError):
                policy.check_names([name], 'nodisk')
        for name in ('_nx_asset_key.pyd', 'nx.assets'):
            with self.assertRaises(ValueError):
                policy.check_names([name], 'customer')

    def test_default_delivers_only_paired_development_and_customer_writers(self):
        from build import RELEASE, ROOT
        args, roles = parse_args([])
        self.assertEqual(roles, ['full', 'nodisk'])
        self.assertEqual(args.reuse_bootloader, ROOT / '工位私有/nx-writer-internal/NX-Bootloader.bin')
        self.assertEqual(RELEASE['full'] / (policy.NAMES['full'] + '.exe'),
                         ROOT / '工位私有/nx-writer-internal/NX-Writer.exe')
        self.assertEqual(RELEASE['nodisk'] / (policy.NAMES['nodisk'] + '.exe'),
                         ROOT / 'output/nx-writer-protected/NX-Writer-NoDisk.exe')

    def test_nodisk_keeps_image_publishing_without_disk_or_firmware_upload(self):
        for role in ('full', 'nodisk'):
            self.assertEqual(policy.entry_module(role), 'full_entry')
            policy.check_names(policy.REQUIRED[role], role)
            self.assertLessEqual({'full_writer', 'remote_image_dialog',
                                  'remote_image_server', 'remote_image_client', 'publisher_wipe'},
                                 policy.REQUIRED[role])
            self.assertLessEqual({'writer_resources', '_nx_asset_key', 'publisher_secret', 'publisher_seal',
                                  'remote_image_client', 'local_program', 'probe_device'}, policy.native_modules(role))
        self.assertEqual(policy.native_modules('nodisk') | {'publisher_disk'}, policy.native_modules('full'))
        self.assertNotIn('publisher_disk', policy.native_modules('nodisk'))
        for module in ('publisher_disk', 'firmware_upload_dialog'):
            self.assertIn(module, policy.REQUIRED['full'])
            self.assertNotIn(module, policy.REQUIRED['nodisk'])
            self.assertIn(module, policy.excluded_modules('nodisk'))
            self.assertNotIn(module, policy.excluded_modules('full'))

    def test_nodisk_cannot_initialize_a_new_pair_or_select_a_batch(self):
        from contextlib import redirect_stderr
        from io import StringIO
        for flags in (['--role', 'nodisk', '--bootloader-template', 'test.bin'],
                      ['--role', 'full', '--customer-batch', 'batch-001'],
                      ['--role', 'portable', '--customer-batch', 'batch-001']):
            with self.subTest(flags=flags), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                parse_args(flags)
        args, roles = parse_args(['--role', 'full', '--no-usb-disk', '--reuse-bootloader', 'existing.bin'])
        self.assertEqual(roles, ['nodisk'])
        self.assertEqual(args.reuse_bootloader, Path('existing.bin'))
