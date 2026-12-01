"""Publish a local package over HTTP/SQLite and install it on a USB protocol model."""
import os
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import remote_image_flow
from remote_image import RemoteImage
from image_reader import ImageReader
from image_tool import IMAGE_REC_SEALED, IMAGE_REC_SUM, unpack_record
from remote_image_client import RemoteImageClient, RemoteImageRejected
from remote_image_device import CommittedImageError, export_image
from remote_image_server import create_server
from sealed_image import SEALED_MAGIC
from test_remote_image_device import ALG, ALGORITHM, BIN, MemoryProbe, OPT, PROGRAM
from test_remote_image_server import running



class TransferTests(unittest.TestCase):
    def setUp(self):
        self.flow = remote_image_flow
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(folder) / 'images.sqlite3'
        url = self.enterContext(running(create_server('127.0.0.1', 0, self.db, 'publisher')))
        self.publisher = RemoteImageClient(url, 'publisher', sealing_key=bytes(range(32)))
        self.customer = RemoteImageClient(url)
        self.image = RemoteImage(12, 'MM32G0001A', 'local task', '012_demo.bin',
                                 'loader.bin', True, True, 42, PROGRAM, ALGORITHM, OPT)
        self.target = MemoryProbe()
        self.target.add_image(1, program='other.bin')

    def test_incompatible_programmer_is_rejected_before_claim(self):
        self.publisher.publish(self.image, 'unsupported', 1)
        self.target.sealed_image_supported = False
        with self.assertRaisesRegex(RuntimeError, '固件或配置'):
            self.flow.pull_image(self.customer, self.target, 12, 'unsupported')
        self.assertEqual(self.customer.query(12, 'unsupported')['remaining'], 1)
        self.assertEqual(self.target.written, [])

    def test_two_programmers_receive_identical_ciphertext_for_one_release(self):
        self.publisher.publish(self.image, 'shared', 2)
        packages = []
        for programmer in (MemoryProbe(), MemoryProbe()):
            info = self.flow.pull_image(self.customer, programmer, 12, 'shared')
            self.assertNotIn('device_id', info)
            record = unpack_record(programmer.records[12])
            packages.append((programmer.files[(BIN + record['bin']).lower()],
                             programmer.files[(ALG + record['algo']).lower()],
                             programmer.files[(BIN + record['bin'][:-4] + '_opt.bin').lower()]))
        self.assertEqual(packages[0], packages[1])
        self.assertTrue(all(asset.startswith(b'NXS4') for asset in packages[0]))
        self.assertEqual(self.customer.query(12, 'shared')['remaining'], 0)

    def test_legacy_bound_publication_is_rejected_before_usb_or_claim(self):
        self.publisher.publish(self.image, 'legacy', 1)
        with closing(sqlite3.connect(self.db)) as db, db:
            summary = json.loads(db.execute('SELECT summary FROM images WHERE slot = 12').fetchone()[0])
            summary['sealed_suite'] = 'NXS3'
            summary['device_id'] = '0123456789abcdef01234567'
            db.execute('UPDATE images SET summary = ? WHERE slot = 12', (json.dumps(summary),))

        class NoUsb:
            def __getattr__(self, name):
                raise AssertionError(f'USB accessed before rejecting legacy image: {name}')

        with self.assertRaisesRegex(RuntimeError, '重新'):
            self.flow.pull_image(self.customer, NoUsb(), 12, 'legacy')
        self.assertEqual(self.customer.query(12, 'legacy')['used'], 0)

    def test_redeem_local_package_once_then_replace_code(self):
        self.publisher.publish(self.image, '001', 1)
        with self.assertRaises(RemoteImageRejected):
            self.flow.pull_image(self.customer, self.target, 13, '001')
        self.assertEqual(self.target.written, [])
        old_record = self.target.records[1]
        info = self.flow.pull_image(self.customer, self.target, 12, '001')
        self.assertEqual((info['remaining'], self.target.current, self.target.records[1]), (0, 12, old_record))
        self.assertEqual((info['program_name'], info['device_display_name']), ('012_demo.bin', 'demo.bin'))
        self.assertNotIn('device_display_name', self.customer.query(12, '001'))
        record = unpack_record(self.target.records[12])
        self.assertTrue(record['flags'] & IMAGE_REC_SEALED)
        self.assertFalse(record['flags'] & IMAGE_REC_SUM)
        program = self.target.files[(BIN + record['bin']).lower()]
        algorithm = self.target.files[(ALG + record['algo']).lower()]
        opt = self.target.files[(BIN + record['bin'][:-4] + '_opt.bin').lower()]
        for asset, plain in ((program, PROGRAM), (algorithm, ALGORITHM), (opt, OPT)):
            self.assertTrue(asset.startswith(SEALED_MAGIC))
            self.assertEqual(asset[4:20], bytes.fromhex(info["revision"]))
            self.assertNotEqual(asset[26:26 + len(plain)], plain)
        self.assertEqual(self.target.balances[record['bin'].lower()], (True, 42))
        with self.assertRaisesRegex(RuntimeError, '无法导出'):
            export_image(self.target, 12)
        with self.assertRaisesRegex(RuntimeError, '用尽'):
            self.flow.pull_image(self.customer, self.target, 12, '001')
        self.publisher.publish(self.image, '002', 2)
        with self.assertRaises(RemoteImageRejected):
            self.customer.query(12, '001')
        self.assertEqual(self.customer.query(12, '002')['remaining'], 2)

    def test_preflight_failure_preserves_balance_install_failure_consumes_one(self):
        self.publisher.publish(self.image, 'code', 2)
        self.target.free_kb = 0
        with self.assertRaises(RuntimeError):
            self.flow.pull_image(self.customer, self.target, 12, 'code')
        self.assertEqual(self.customer.query(12, 'code')['remaining'], 2)
        self.assertEqual(self.target.written, [])
        self.target.free_kb = 8000
        self.target.fail_push = 'stg.dat'
        with self.assertRaisesRegex(RuntimeError, '已扣.*剩余 1 次'):
            self.flow.pull_image(self.customer, self.target, 12, 'code')
        self.assertEqual(self.customer.query(12, 'code')['remaining'], 1)
        self.assertEqual(self.target.current, 1)

    def test_client_transfer_and_rollback_never_open_host_files_for_writing(self):
        self.publisher.publish(self.image, 'ram', 2)
        reader = ImageReader(self.publisher.url)
        owner = threading.get_ident()
        active = True
        writes = []

        def observe(event, args):
            if not active or threading.get_ident() != owner:
                return  # Server uses its own SQLite database in a different thread.
            if event in ('tempfile.mkdtemp', 'tempfile.mkstemp', 'os.mkdir', 'os.rename') or (
                    event == 'open' and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)):
                writes.append(event)

        sys.addaudithook(observe)
        try:
            self.assertEqual(reader.query(12, 'ram')['used'], 0)
            self.assertEqual(self.flow.pull_image(reader, self.target, 12, 'ram')['used'], 1)
            record = unpack_record(self.target.records[12])
            self.assertTrue(self.target.files[(BIN + record['bin']).lower()].startswith(SEALED_MAGIC))
            self.target.fail_push = 'stg.dat'
            with self.assertRaisesRegex(RuntimeError, '已扣'):
                self.flow.pull_image(reader, self.target, 12, 'ram')
        finally:
            active = False
        self.assertEqual(writes, [])

    def test_confirmed_write_with_cleanup_warning_remains_successful(self):
        from remote_image_device import InstalledImage
        self.publisher.publish(self.image, 'code', 1)
        installed = InstalledImage('r010203040506.bin', '旧文件未清理')
        with patch.object(self.flow, 'install_image', return_value=installed):
            info = self.flow.pull_image(self.customer, self.target, 12, 'code')
        self.assertEqual((info['remaining'], info.get('warning')), (0, '旧文件未清理'))
        self.assertEqual((info['program_name'], info['device_display_name']), ('012_demo.bin', 'r010203040506.bin'))

    def test_known_committed_write_reports_only_selection_uncertainty(self):
        self.publisher.publish(self.image, 'code', 1)
        with patch.object(self.flow, 'install_image', side_effect=CommittedImageError('无法读取当前选择')):
            with self.assertRaisesRegex(RuntimeError, '镜像 012 已写入.*核对当前选择') as caught:
                self.flow.pull_image(self.customer, self.target, 12, 'code')
        self.assertIn('剩余 0 次', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
