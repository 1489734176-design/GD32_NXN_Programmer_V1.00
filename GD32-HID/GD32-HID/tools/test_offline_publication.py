"""Exercise the main-window publisher and a separate receiving programmer."""
import base64
import http.client
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import daplink_manager as host
from intelhex import IntelHex
from image_tool import IMAGE_REC_SEALED, IMAGE_REC_SUM, unpack_record
from local_program import LoadedProgram
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QFileDialog
import remote_image_dialog as remote_ui
from remote_image_client import RemoteImageClient
from remote_image_device import CHANNEL_B, CHANNEL_SET, _opt_name, export_image
from remote_image_flow import pull_image
from publisher_seal import _seal_asset
from remote_image_server import create_server
from test_remote_image_device import ALG, BIN, MemoryProbe
from test_remote_image_server import running


FLEET_KEY = bytes(range(32))


class ImageInfoTest(unittest.TestCase):
    def test_image_info_accepts_older_firmware_and_checks_display_capability_bit(self):
        device = host.DAPLinkDevice()
        response = b"\x00\x01\x64\x09\x01\x01\x00\x00\x00"
        for suffix, capability in ((b"", False), (b"\x02", False), (b"\x01", True)):
            with self.subTest(suffix=suffix), patch.object(device, "_send_cmd", return_value=response + suffix):
                info = device.image_info()
                self.assertEqual((info["current"], info["seq"], info["display_name"]), (9, 1, capability))


class OfflinePublicationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("publisher_secret.load_sealing_key", return_value=FLEET_KEY))
        self.url = self.enterContext(running(create_server("127.0.0.1", 0, self.folder / "db", "publisher")))
        self.enterContext(patch.object(remote_ui, "DEFAULT_URL", self.url))
        self.enterContext(patch.object(remote_ui, "DEFAULT_KEY_PATH", self.folder / "unused-key"))
        self.window = host.DAPLinkManager(auto_connect=False)
        self.addCleanup(self.window.close)

    def publish_and_query(self):
        logs = []

        def run_dialog(dialog):
            dialog.edit_key.setText("publisher")
            dialog.edit_code.setText("020927")
            dialog.spin_limit.setValue(1)
            for button in (dialog.btn_publish, dialog.btn_query):
                button.click()
                deadline = time.monotonic() + 5
                while dialog.worker is not None and time.monotonic() < deadline:
                    QTest.qWait(10)
            logs.append(dialog.log.toPlainText())
            return 0

        with patch.object(remote_ui.RemoteImageDialog, "exec_", run_dialog):
            self.window.btn_remote_image.click()
        self.assertTrue(logs)
        self.assertIn("推送成功", logs[0])
        self.assertIn("查询成功", logs[0])
        return logs[0]

    def assert_sealed_contents(self, data, actual, receipt, role):
        expected_role = role | 0x80 if receipt["opt_size"] else role
        expected = _seal_asset(data, FLEET_KEY,
                               bytes.fromhex(receipt["revision"]), receipt["slot"], expected_role)
        self.assertEqual(actual, expected)

    def test_loaded_hex_and_publisher_settings_reach_another_programmer(self):
        find = self.enterContext(patch.object(host.usb.core, "find", side_effect=AssertionError("unexpected USB")))
        window = self.window
        self.assertIn(window.btn_load_program, window.toolbar.actions())
        self.assertEqual(window.btn_load_program.text(), "打开Flash文件")
        self.assertTrue(window.main_page.isAncestorOf(window.btn_inject_program))
        image_path = self.folder / "board.hex"
        ih = IntelHex()
        ih[0x08000010] = 1
        ih[0x08000012] = 0x34
        ih.write_hex_file(str(image_path))
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(image_path), "")):
            window.btn_load_program.trigger()
        image_path.unlink()
        self.assertFalse(window.btn_inject_program.isEnabled())
        window.cmb_chip.setCurrentIndex(window.cmb_chip.findText("NX32F001T"))
        window.cmb_image.setCurrentIndex(window.cmb_image.findData(70))
        window.edit_image_desc.setText("LOT-70")
        window.chk_channel_b.setChecked(True)
        window.chk_quota.setChecked(True)
        window.spin_quota.setValue(561)
        window.chk_opt.setChecked(True)
        expected_opt = window._build_opt_bytes()
        publication = []
        original_send = http.client.HTTPConnection.send

        def capture_publish(connection, data):
            if isinstance(data, bytes) and data.startswith(b"{"):
                request = json.loads(data)
                if "package" in request:
                    publication.append(request)
            return original_send(connection, data)

        with patch.object(http.client.HTTPConnection, "send", capture_publish):
            log = self.publish_and_query()
        request, = publication
        self.assertNotIn("device_id", request["summary"])
        self.assertEqual(base64.b64decode(request["package"], validate=True)[:4], b"NXS4")
        for label in ("NX32F001T", "561", "密文 SUM32"):
            self.assertIn(label, log)
        for old_label in ("MM32G", "算法", "设备烧录次数"):
            self.assertNotIn(old_label, log)
        find.assert_not_called()

        receiver = MemoryProbe()
        receipt = pull_image(RemoteImageClient(self.url), receiver, 70, "020927")
        self.assertEqual((receipt["limit"], receipt["remaining"]), (1, 0))
        saved = unpack_record(receiver.records[70])
        program = saved["bin"].lower()
        self.assertEqual((saved["chip"], saved["desc"]), ("MM32G0001A", "LOT-70"))
        self.assertEqual(receiver.balances[program], (True, 561))
        expected_flags = IMAGE_REC_SEALED | CHANNEL_SET | CHANNEL_B
        self.assertEqual(saved["flags"] & (expected_flags | IMAGE_REC_SUM), expected_flags)
        self.assert_sealed_contents(b"\x01\xff\x34", receiver.files[BIN + program], receipt, 1)
        self.assert_sealed_contents(expected_opt, receiver.files[BIN + _opt_name(program)], receipt, 3)
        self.assertTrue(receiver.files[ALG + saved["algo"].lower()].startswith(b"NXS4"))
        with self.assertRaisesRegex(RuntimeError, "无法导出"):
            export_image(receiver, 70)
        self.assertEqual(receiver.current, 70)

    def test_saved_slot_can_still_be_published_with_the_selected_burn_limit(self):
        probe = MemoryProbe()
        probe.identity = ('serial', 'TEST-DEVICE')
        probe.add_image(70, chip="MM32SPIN0230", desc="ON-DEVICE", data=b"saved slot")
        self.window.cmb_image.setCurrentIndex(self.window.cmb_image.findData(70))
        self.window.chk_quota.setChecked(True)
        self.window.spin_quota.setValue(612)
        with patch.object(self.window, "device", probe), \
                patch.object(probe, "get_burn_quota", side_effect=AssertionError("unexpected quota read")), \
                patch.object(probe, "quota_peek", side_effect=AssertionError("unexpected quota read")):
            log = self.publish_and_query()
        self.assertIn("NX32F002TS", log)
        self.assertIn("612 次", log)
        client = RemoteImageClient(self.url)
        info = client.query(70, "020927")
        image, receipt = client.claim(70, "020927", info["revision"])
        self.assertEqual((receipt["desc"], receipt["quota_remaining"]), ("ON-DEVICE", 612))
        self.assert_sealed_contents(b"saved slot", image.assets["program"], receipt, 1)

    def test_pull_keeps_original_name_and_initializes_new_batch_despite_device_collision(self):
        image = LoadedProgram("BLDC-6Step.bin", b"\x03\x12").as_remote_image(
            9, "MM32G0001A", "32", True, True, 100, b"\x7f\x80")
        RemoteImageClient(self.url, "publisher").publish(image, "020927", 1)
        target = MemoryProbe()
        image_info = target.image_info
        target.image_info = lambda: dict(image_info(), display_name=True)
        target.add_image(9, program=image.program_name, data=b"previous release")
        original = image.program_name.lower()
        target.batch_stats[original] = (110, 12)
        target.balances[original] = (True, 98)
        target.files[BIN + "bldc-6step.bin"] = b"manual file"
        target.saved = target.current = 9

        receipt = pull_image(RemoteImageClient(self.url), target, 9, "020927")
        actual = unpack_record(target.records[9])["bin"].lower()
        self.assertNotEqual(actual, original)
        self.assertEqual(receipt["device_display_name"], "BLDC-6Step.bin")
        self.assertEqual((receipt["used"], receipt["remaining"]), (1, 0))
        with self.assertRaisesRegex(RuntimeError, "无法导出"):
            export_image(target, 9)
        self.assert_sealed_contents(image.program, target.files[BIN + actual], receipt, 1)
        self.assertEqual(target.batch_stats[actual], (100, 0))
        self.assertEqual(target.balances[actual], (True, 100))
        self.assertTrue(target.burn_current())
        self.assertTrue(target.burn_current())
        self.assertEqual(target.batch_stats[actual], (100, 2))
        self.assertEqual(target.balances[actual], (True, 98))
        self.assertEqual(target.batch_stats[original], (110, 12))
        self.assertEqual(target.files[BIN + "bldc-6step.bin"], b"manual file")


if __name__ == "__main__":
    unittest.main()
