import base64
import json
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import UUID
from zipfile import ZipFile

import release_policy as policy
from build import TOOLS, ROOT, release_pair
from publisher_seal import seal_firmware
from publisher_secret import BOOT_MARKER, pair_bootloader

SEALED_CODE = b'NXBL-SEALED-UPD1\0' b'0:/update/DAPlink.nxu\0' b'0:/update/result.txt\0'


class ArchivePolicyTests(unittest.TestCase):
    def test_customer_rejects_every_publisher_module_in_archive_or_pyz(self):
        for name in ('daplink_manager', 'full_writer', 'remote_image_server',
                     'remote_image_client', 'remote_image_dialog', 'publisher_seal',
                     'publisher_secret', '_nx_release_seal', 'firmware_upload_dialog', 'publisher_disk', 'publisher_wipe'):
            for spelling in (name, name + '.pyc', 'nested/' + name + '.py', 'nested.' + name):
                with self.subTest(spelling=spelling), self.assertRaises(ValueError):
                    policy.check_names([spelling], 'customer')

    def test_private_files_disallowed_in_both_flavors(self):
        for role in ('full', 'customer'):
            for name in ('sub/.remote_image_service/state', 'Publisher.KEY',
                         'sub\\images.sqlite3', 'app.db-wal', '.env.local',
                         'NX-Bootloader.bin', 'nested/NX-Bootloader-Template.BIN',
                         'debug/NX-Bootloader-USBDISK.bin', 'DAPlink-USBDISK.bin', 'DAPlink.bin'):
                with self.subTest(name=name, role=role), self.assertRaises(ValueError):
                    policy.check_names([name], role)

    def test_only_requested_project_data_is_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'algorithms').mkdir()
            good = ['nxn_brand.png', 'chip_config.json', 'boot_logo.bin', 'algorithms/a.bin']
            for name in good + ['publisher.key', 'algorithms/test.db', 'user.bin']:
                (root / name).write_bytes(b'fixture')
            self.assertEqual(set(good), set(policy.project_assets(root, 'full')))
            self.assertEqual(['nxn_brand.png'], policy.project_assets(root, 'customer'))

    def test_customer_rejects_local_algorithm_and_chip_data(self):
        for name in ('chip_config.json', 'renamed/CHIP_CONFIG.JSON', 'algorithms/foo.bin', 'boot_logo.bin'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                policy.check_names([name], 'customer')

    def test_desktop_roles_require_their_own_firmware_modules(self):
        self.assertLessEqual({'firmware_package', 'firmware_upgrade'}, policy.REQUIRED['customer'])
        self.assertLessEqual({'firmware_package', 'firmware_upload_dialog'}, policy.REQUIRED['full'])
        policy.check_names(policy.REQUIRED['customer'], 'customer')

    def test_standalone_bundle_serves_firmware_without_source_or_site_packages(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        archive = root / 'server.zip'
        policy.write_server_bundle(TOOLS, archive)
        extracted = root / 'extracted'
        with ZipFile(archive) as server:
            self.assertCountEqual(server.namelist(), policy.SERVER_FILES)
            self.assertIn('firmware_package.py', server.namelist())
            self.assertTrue({'publisher_secret.py', 'publisher_seal.py', 'firmware_upload_dialog.py',
                             'firmware_upgrade.py', '_nx_release_seal.py'}.isdisjoint(server.namelist()))
            for name in policy.SERVER_FILES:
                self.assertEqual(server.read(name), (TOOLS / name).read_bytes(), name)
            server.extractall(extracted)

        app = struct.pack('<II', 0x20001000, 0x0800C009) + bytes(range(64))
        package, summary = seal_firmware(app, 'DAPlink.bin', bytes(range(32)), UUID(int=7))
        request = dict(code='test-code', summary=summary, package=base64.b64encode(package).decode('ascii'))
        # Run outside the extracted tree with just stdlib + the deployed modules.
        smoke = '''
import base64, importlib.util, json, sys
from pathlib import Path
from threading import Thread
from urllib.request import Request, urlopen
sys.path.insert(0, sys.argv[1])
from image_reader import ImageReader
from remote_image_server import create_server
assert importlib.util.find_spec('publisher_secret') is None
assert importlib.util.find_spec('publisher_seal') is None
request = json.load(sys.stdin)
with create_server('127.0.0.1', 0, Path(sys.argv[2]), 'test-publisher') as server:
    thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02})
    thread.start()
    try:
        url = f'http://127.0.0.1:{server.server_port}'
        publish = Request(url + '/v5/firmware-publish', data=json.dumps(request).encode(),
                          headers={'Authorization': 'Bearer test-publisher', 'Content-Type': 'application/json'})
        with urlopen(publish, timeout=3) as response:
            assert json.load(response)['info']['downloads'] == 0
        package, info = ImageReader(url).download_firmware(request['code'])
        assert package == base64.b64decode(request['package']) and info['downloads'] == 1
    finally:
        server.shutdown()
        thread.join()
'''
        result = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', smoke, extracted, root / 'test.db'],
                                cwd=root, input=json.dumps(request).encode(), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_factory_rejects_missing_or_conflicting_update_paths_before_pair_or_reuse(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        template, paired = root / 'template.bin', root / 'paired.bin'
        for code in (SEALED_CODE + b'NXBL-PRIVATE-MSC1\0',
                     SEALED_CODE.replace(b'NXBL-SEALED-UPD1', b'old'),
                     SEALED_CODE.replace(b'DAPlink.nxu', b'old'),
                     SEALED_CODE.replace(b'result.txt', b'old'),
                     SEALED_CODE + b'0:/update/DAPlink.bin\0', SEALED_CODE + b'NXBL-USB-UPD1\0'):
            with self.subTest(code=code):
                template.write_bytes(code + BOOT_MARKER)
                paired.write_bytes(pair_bootloader(code + BOOT_MARKER, key=bytes(range(32)))[0])
                for paths in ((template, None), (None, paired)):
                    with self.assertRaisesRegex(ValueError, 'Factory bootloader'):
                        release_pair(*paths)
        template.write_bytes(SEALED_CODE)
        boot, key = release_pair(template, None)
        paired.write_bytes(boot)
        self.assertEqual(release_pair(None, paired), (boot, key))


if __name__ == '__main__':
    unittest.main()
