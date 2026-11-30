"""Exercise the main-window publisher and a separate receiving programmer."""
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import daplink_manager as host
from intelhex import IntelHex
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QFileDialog
import remote_image_dialog as remote_ui
from remote_image_client import RemoteImageClient
from remote_image_device import export_image
from remote_image_flow import pull_image
from remote_image_server import create_server
from test_remote_image_device import MemoryProbe
from test_remote_image_server import running


class OfflinePublicationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.url = self.enterContext(running(create_server("127.0.0.1", 0, self.folder / "db", "publisher")))
        self.enterContext(patch.object(remote_ui, "DEFAULT_URL", self.url))
        self.enterContext(patch.object(remote_ui, "DEFAULT_KEY_PATH", self.folder / "unused-key"))
        self.window = host.DAPLinkManager()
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

    def test_loaded_hex_and_publisher_settings_reach_another_programmer(self):
        find = self.enterContext(patch.object(host.usb.core, "find", side_effect=AssertionError("unexpected USB")))
        window = self.window
        actions = {action.text().split()[-1]: action for action in window.toolbar.actions() if action.text()}
        self.assertIn("从文件载入", actions)
        self.assertIn("注入烧录器", actions)
        image_path = self.folder / "board.hex"
        ih = IntelHex()
        ih[0x08000010] = 1
        ih[0x08000012] = 0x34
        ih.write_hex_file(str(image_path))
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(image_path), "")):
            actions["从文件载入"].trigger()
        image_path.unlink()
        self.assertFalse(actions["注入烧录器"].isEnabled())
        window.cmb_chip.setCurrentIndex(window.cmb_chip.findText("NX32F001T"))
        window.cmb_image.setCurrentIndex(window.cmb_image.findData(70))
        window.edit_image_desc.setText("LOT-70")
        window.chk_channel_b.setChecked(True)
        window.chk_quota.setChecked(True)
        window.spin_quota.setValue(561)
        window.chk_opt.setChecked(True)
        expected_opt = window._build_opt_bytes()
        log = self.publish_and_query()
        for label in ("NX32F001T", "561", "00000134"):
            self.assertIn(label, log)
        for old_label in ("MM32G", "算法", "设备烧录次数"):
            self.assertNotIn(old_label, log)
        find.assert_not_called()

        receiver = MemoryProbe()
        receipt = pull_image(RemoteImageClient(self.url), receiver, 70, "020927")
        self.assertEqual((receipt["limit"], receipt["remaining"]), (1, 0))
        saved = export_image(receiver, 70)
        self.assertEqual((saved.program, saved.opt, saved.desc), (b"\x01\xff\x34", expected_opt, "LOT-70"))
        self.assertEqual((saved.chip, saved.channel_b, saved.quota_enabled, saved.quota_remaining),
                         ("MM32G0001A", True, True, 561))
        self.assertEqual(receiver.current, 70)

    def test_saved_slot_can_still_be_published_with_the_selected_burn_limit(self):
        probe = MemoryProbe()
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
        image, _ = client.claim(70, "020927", info["revision"])
        self.assertEqual((image.program, image.desc, image.quota_remaining), (b"saved slot", "ON-DEVICE", 612))


if __name__ == "__main__":
    unittest.main()
