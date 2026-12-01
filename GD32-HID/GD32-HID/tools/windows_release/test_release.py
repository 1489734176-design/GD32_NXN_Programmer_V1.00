import tempfile
import unittest
from pathlib import Path

import release_policy as policy


class ArchivePolicyTests(unittest.TestCase):
    def test_customer_rejects_every_publisher_module_in_archive_or_pyz(self):
        for name in ('daplink_manager', 'full_writer', 'remote_image_server',
                     'remote_image_client', 'remote_image_dialog', 'publisher_seal',
                     'publisher_secret', '_nx_release_seal'):
            for spelling in (name, name + '.pyc', 'nested/' + name + '.py', 'nested.' + name):
                with self.subTest(spelling=spelling), self.assertRaises(ValueError):
                    policy.check_names([spelling], 'customer')

    def test_private_files_disallowed_in_both_flavors(self):
        for role in ('full', 'customer'):
            for name in ('sub/.remote_image_service/state', 'Publisher.KEY',
                         'sub\\images.sqlite3', 'app.db-wal', '.env.local',
                         'NX-Bootloader.bin', 'nested/NX-Bootloader-Template.BIN'):
                with self.subTest(name=name, role=role), self.assertRaises(ValueError):
                    policy.check_names([name], role)

    def test_only_requested_project_data_is_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'algorithms').mkdir()
            good = ['nxn_brand.png', 'chip_config.json', 'algorithms/a.bin']
            for name in good + ['publisher.key', 'algorithms/test.db', 'user.bin']:
                (root / name).write_bytes(b'fixture')
            self.assertEqual(set(good), set(policy.project_assets(root, 'full')))
            self.assertEqual(['nxn_brand.png'], policy.project_assets(root, 'customer'))

    def test_customer_rejects_local_algorithm_and_chip_data(self):
        for name in ('chip_config.json', 'renamed/CHIP_CONFIG.JSON', 'algorithms/foo.bin'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                policy.check_names([name], 'customer')


if __name__ == '__main__':
    unittest.main()
