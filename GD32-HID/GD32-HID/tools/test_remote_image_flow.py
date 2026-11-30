"""Publish a local package over HTTP/SQLite and install it on a USB protocol model."""
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import remote_image_flow
from remote_image import RemoteImage
from image_reader import ImageReader
from remote_image_client import RemoteImageClient, RemoteImageRejected
from remote_image_device import CommittedImageError, export_image
from remote_image_server import create_server
from test_remote_image_device import ALGORITHM, MemoryProbe, OPT, PROGRAM
from test_remote_image_server import running


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.flow = remote_image_flow
        folder = self.enterContext(tempfile.TemporaryDirectory())
        url = self.enterContext(running(create_server('127.0.0.1', 0, Path(folder) / 'db', 'publisher')))
        self.publisher = RemoteImageClient(url, 'publisher')
        self.customer = RemoteImageClient(url)
        self.image = RemoteImage(12, 'MM32G0001A', 'local task', '012_demo.bin',
                                 'loader.bin', True, True, 42, PROGRAM, ALGORITHM, OPT)
        self.target = MemoryProbe()
        self.target.add_image(1, program='other.bin')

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
        installed = export_image(self.target, 12)
        self.assertEqual((installed.program, installed.opt, installed.quota_remaining), (PROGRAM, OPT, 42))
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
            self.assertEqual(export_image(self.target, 12), self.image)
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
