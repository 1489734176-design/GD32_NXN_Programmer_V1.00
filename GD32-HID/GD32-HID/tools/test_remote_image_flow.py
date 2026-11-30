"""End-to-end local HTTP/SQLite distribution between two USB protocol models."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import remote_image_flow
from remote_image_client import RemoteImageClient, RemoteImageRejected
from remote_image_device import CommittedImageError, export_image
from remote_image_server import create_server
from test_remote_image_device import MemoryProbe, OPT, PROGRAM
from test_remote_image_server import running


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.flow = remote_image_flow
        folder = self.enterContext(tempfile.TemporaryDirectory())
        url = self.enterContext(running(create_server('127.0.0.1', 0, Path(folder) / 'db', 'publisher')))
        self.publisher = RemoteImageClient(url, 'publisher')
        self.customer = RemoteImageClient(url)
        self.source, self.target = MemoryProbe(), MemoryProbe()
        self.source.add_image(12)
        self.target.add_image(1, program='other.bin')

    def test_two_probes_redeem_selected_slot_once_then_replace_code(self):
        self.flow.publish_image(self.publisher, self.source, 12, '001', 1)
        with self.assertRaises(RemoteImageRejected):
            self.flow.pull_image(self.customer, self.target, 13, '001')
        self.assertEqual(self.target.written, [])
        old_record = self.target.records[1]
        info = self.flow.pull_image(self.customer, self.target, 12, '001')
        self.assertEqual((info['remaining'], self.target.current, self.target.records[1]), (0, 12, old_record))
        installed = export_image(self.target, 12)
        self.assertEqual((installed.program, installed.opt, installed.quota_remaining), (PROGRAM, OPT, 42))
        with self.assertRaisesRegex(RuntimeError, '用尽'):
            self.flow.pull_image(self.customer, self.target, 12, '001')
        self.flow.publish_image(self.publisher, self.source, 12, '002', 2)
        with self.assertRaises(RemoteImageRejected):
            self.customer.query(12, '001')
        self.assertEqual(self.customer.query(12, '002')['remaining'], 2)

    def test_preflight_failure_preserves_balance_install_failure_consumes_one(self):
        self.flow.publish_image(self.publisher, self.source, 12, 'code', 2)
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

    def test_confirmed_write_with_cleanup_warning_remains_successful(self):
        self.flow.publish_image(self.publisher, self.source, 12, 'code', 1)
        with patch.object(self.flow, 'install_image', return_value='旧文件未清理'):
            info = self.flow.pull_image(self.customer, self.target, 12, 'code')
        self.assertEqual((info['remaining'], info.get('warning')), (0, '旧文件未清理'))

    def test_known_committed_write_reports_only_selection_uncertainty(self):
        self.flow.publish_image(self.publisher, self.source, 12, 'code', 1)
        with patch.object(self.flow, 'install_image', side_effect=CommittedImageError('无法读取当前选择')):
            with self.assertRaisesRegex(RuntimeError, '镜像 012 已写入.*核对当前选择') as caught:
                self.flow.pull_image(self.customer, self.target, 12, 'code')
        self.assertIn('剩余 0 次', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
