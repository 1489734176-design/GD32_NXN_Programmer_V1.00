"""Exercise the customer window against a disposable real mirror and simulated USB."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QMessageBox

from customer_writer import CustomerWriter
from image_reader import DEFAULT_URL, ImageReader
from image_tool import IMAGE_REC_SEALED, unpack_record
from remote_image import RemoteImage
from remote_image_client import RemoteImageClient
from remote_image_server import create_server
from test_remote_image_device import ALGORITHM, BIN, MemoryProbe, PROGRAM
from test_remote_image_server import running



class CustomerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.url = self.enterContext(running(create_server('127.0.0.1', 0, self.root/'db', 'admin')))
        self.code = '001-test-secret'
        img = RemoteImage(7, 'MM32G0001A', 'line A', 'demo.bin', 'algo.bin', False, False, 0, PROGRAM, ALGORITHM)
        RemoteImageClient(self.url, 'admin', sealing_key=bytes(range(32))).publish(img, self.code, 2)
        self.probe = MemoryProbe()
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.root/'customer')))
        self.ui = CustomerWriter(device_factory=lambda: self.probe)
        self.addCleanup(self.ui.close)
        self.ui.address.setText(self.url)
        self.ui.slot.setCurrentText('007')
        self.ui.code.setText(self.code)

    def click(self, button):
        self.assertTrue(button.isEnabled())
        button.click()
        end = time.monotonic() + 8
        while self.ui.worker and time.monotonic() < end:
            QTest.qWait(10)
        self.assertIsNone(self.ui.worker)

    def test_query_without_usb_preserves_only_session_log(self):
        self.probe.connected = False
        self.click(self.ui.query)
        self.assertIn('剩余 2 次', self.ui.details.toPlainText())
        self.assertIn('镜像 007', self.ui.details.toPlainText())
        self.assertFalse(hasattr(ImageReader(self.url), 'publish'))
        self.assertIn('查询成功', self.ui.log.toPlainText())
        self.assertNotIn(self.code, self.ui.log.toPlainText())
        self.assertFalse((self.root/'customer').exists())
        resumed = CustomerWriter()
        self.addCleanup(resumed.close)
        self.assertEqual(resumed.address.text(), DEFAULT_URL)
        self.assertEqual(resumed.log.toPlainText(), '')
        self.assertEqual(resumed.code.text(), '')
        self.ui.slot.setCurrentText('099')
        self.assertFalse(self.ui.details.toPlainText())

    def test_pull_charges_once_and_handles_disconnected_probe_and_cancel(self):
        self.probe.add_image(1, program='other.bin')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.No):
            self.click(self.ui.pull)
        self.probe.connected = False
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
            self.click(self.ui.pull)
            self.assertIn('拉取失败', self.ui.log.toPlainText())
            self.assertEqual(ImageReader(self.url).query(7, self.code)['used'], 0)
            self.probe.connected = True
            self.click(self.ui.pull)
        self.assertIn('拉取成功', self.ui.log.toPlainText())
        self.assertFalse((self.root/'customer').exists())
        self.assertEqual((self.probe.current, ImageReader(self.url).query(7, self.code)['used']), (7, 1))
        record = unpack_record(self.probe.records[7])
        self.assertTrue(record['flags'] & IMAGE_REC_SEALED)
        self.assertEqual(self.probe.files[(BIN + record['bin']).lower()][:4], b'NXS4')

    def test_invalid_inputs_and_error_redaction(self):
        for address in ('xxx', 'http://user:pw@localhost', 'http://localhost:99999', 'http://localhost?q=secret'):
            self.ui.address.setText(address)
            self.assertFalse(self.ui.query.isEnabled())
        self.ui.address.setText(self.url)
        self.ui.slot.setEditText('100')
        self.assertFalse(self.ui.pull.isEnabled())
        self.ui.slot.setEditText('7')
        with patch.object(ImageReader, 'query', side_effect=ValueError('错误：' + self.code)):
            self.click(self.ui.query)
        self.assertNotIn(self.code, self.ui.log.toPlainText())
        self.assertIn('查询失败', self.ui.log.toPlainText())

    def test_numeric_code_does_not_hide_receipt_counts_on_failed_install(self):
        self.ui.code.setText('1')
        self.probe.add_image(1, program='other.bin')
        self.probe.fail_push = 'stg.dat'
        image = RemoteImage(7, 'MM32G0001A', '', 'demo.bin', 'algo.bin', False, False, 0, PROGRAM, ALGORITHM)
        RemoteImageClient(self.url, 'admin', sealing_key=bytes(range(32))).publish(image, '1', 2)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
            self.click(self.ui.pull)
        self.assertIn('服务器已扣 1 次，已用 1 次，剩余 1 次', self.ui.log.toPlainText())
