"""镜像推取窗口测试，USB 和 HTTP 边界均由模拟对象代替。"""
import os
import struct
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import daplink_manager as host
from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog, QLineEdit, QMessageBox, QPushButton


CODE = "001260"
KEY = "private-publisher-credential"
INFO = dict(slot=7, chip="MM32G0001A", desc="Blue board", program_name="007_blue.bin",
            algorithm_name="mm32.bin", channel_b=True, quota_enabled=True, quota_remaining=17,
            checksum=0xA1B2C3D4, program_size=1024, algorithm_size=128, opt_size=16,
            algorithm_sha256="a" * 64, revision="revision-2", published_at="2026-11-27T10:05:12Z",
            limit=5, used=2, remaining=3)


class RemoteImageDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def until(self, predicate):
        deadline = time.monotonic() + 4
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(predicate(), "等待窗口操作完成超时")

    def test_entry_requires_numbered_slot_and_exclusive_access_even_while_offline(self):
        window = host.DAPLinkManager()
        self.addCleanup(window.close)
        button = next((b for b in window.findChildren(QPushButton) if b.text() == "镜像推取"), None)
        self.assertIsNotNone(button, "主界面缺少镜像推取入口")
        self.assertFalse(button.isEnabled())
        window.cmb_image.setCurrentIndex(window.cmb_image.findData(0))
        self.assertTrue(button.isEnabled())
        window._usb_busy = True
        window._update_toolbar_state()
        self.assertFalse(button.isEnabled())
        window._usb_busy = False
        window._connection_job = object()
        try:
            window._update_toolbar_state()
            self.assertFalse(button.isEnabled())
        finally:
            window._connection_job = None
        window.cmb_image.setCurrentIndex(window.cmb_image.findData(99))
        self.assertTrue(button.isEnabled())

    def test_main_pauses_connection_checks_for_dialog_and_releases_device_on_close(self):
        window = host.DAPLinkManager()
        self.addCleanup(window.close)
        window.cmb_image.setCurrentIndex(window.cmb_image.findData(7))
        opened = []

        def inspect(dialog):
            opened.append((dialog.slot, dialog.device is window.device,
                           window._usb_busy, window.btn_remote_image.isEnabled()))
            window._watch_connection = True
            try:
                window._poll_connection()
            finally:
                window._watch_connection = False
            return QDialog.Rejected

        with patch.object(QDialog, "exec_", inspect), patch.object(host, "ConnectionWorker") as poll:
            window.btn_remote_image.click()
        self.assertEqual(opened, [(7, True, True, False)])
        poll.assert_not_called()
        self.assertFalse(window._usb_busy)
        self.assertTrue(window.btn_remote_image.isEnabled())

    def open_dialog(self):
        from remote_image_dialog import RemoteImageDialog
        dialog = RemoteImageDialog(7, object())
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        dialog.edit_key.clear()
        dialog.edit_code.setText(CODE)
        return dialog

    def test_query_without_device_logs_actual_publication_and_quotas_without_charging(self):
        dialog = self.open_dialog()
        from remote_image_dialog import DEFAULT_URL
        self.assertFalse(dialog.btn_publish.isEnabled())
        dialog.edit_key.setText(KEY)
        self.assertEqual(dialog.edit_key.echoMode(), QLineEdit.Password)
        gui_thread = threading.get_ident()
        actions = []

        def query(slot, code):
            actions.append((slot, code, threading.get_ident()))
            return INFO

        with patch("remote_image_dialog.RemoteImageClient") as client:
            client.return_value.query.side_effect = query
            dialog.btn_query.click()
            self.until(lambda: dialog.btn_query.isEnabled())
            client.assert_called_once_with(DEFAULT_URL, publisher_key="")
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0][:2], (7, CODE))
        self.assertNotEqual(actions[0][2], gui_thread)
        log = dialog.log.toPlainText()
        local_time = datetime(2026, 11, 27, 10, 5, 12, tzinfo=timezone.utc).astimezone()
        for field in ("007", "Blue board", "MM32G0001A", "A1B2C3D4",
                      local_time.strftime("%Y-%m-%d %H:%M:%S %z"), "设备烧录",
                      "17", "允许 5", "已提取 2", "剩余 3"):
            self.assertIn(field, log)
        self.assertNotIn(CODE, log)
        self.assertNotIn(KEY, log)
        self.assertTrue(all(line.startswith("[") for line in log.splitlines()))

    def test_pull_requires_overwrite_and_charge_confirmation_and_cannot_close_while_busy(self):
        dialog = self.open_dialog()
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        calls = []

        def pull(client, device, slot, code):
            calls.append((device, slot, code))
            entered.set()
            release.wait(3)
            return INFO

        with patch("remote_image_dialog.pull_image", side_effect=pull), \
                patch.object(QMessageBox, "question", side_effect=[QMessageBox.No, QMessageBox.Yes]) as ask:
            dialog.btn_pull.click()
            self.assertFalse(calls)
            question = ask.call_args.args[2]
            for detail in ("007", "覆盖", "扣"):
                self.assertIn(detail, question)
            dialog.btn_pull.click()
            self.until(entered.is_set)
            try:
                for button in (dialog.btn_pull, dialog.btn_query, dialog.btn_publish):
                    self.assertFalse(button.isEnabled())
                QTest.keyClick(dialog, Qt.Key_Escape)
                self.assertFalse(dialog.close())
                self.assertTrue(dialog.isVisible())
                dialog.btn_pull.click()
            finally:
                release.set()
            self.until(lambda: dialog.btn_query.isEnabled())
        self.assertEqual(calls, [(dialog.device, 7, CODE)])
        self.assertIn("拉取成功", dialog.log.toPlainText())
        self.assertTrue(dialog.close())

    def test_publish_uses_extraction_limit_and_reports_open_failure_without_credentials(self):
        dialog = self.open_dialog()
        dialog.edit_key.setText(KEY)
        dialog.spin_limit.setValue(13)
        with patch("remote_image_dialog.publish_image", side_effect=ConnectionError(
                f"未找到烧录器，提取码={CODE}，发布凭据={KEY}")) as publish, \
                patch("remote_image_dialog.RemoteImageClient") as client:
            dialog.btn_publish.click()
            self.until(lambda: dialog.btn_publish.isEnabled())
            publish.assert_called_once_with(client.return_value, dialog.device, 7, CODE, 13)
            self.assertEqual(client.call_args.kwargs["publisher_key"], KEY)
        log = dialog.log.toPlainText()
        self.assertIn("未找到烧录器", log)
        self.assertNotIn(CODE, log)
        self.assertNotIn(KEY, log)
        dialog.edit_code.setText("  ")
        self.assertFalse(any(b.isEnabled() for b in (dialog.btn_query, dialog.btn_pull, dialog.btn_publish)))

    def test_short_code_preserves_actual_charged_counts_and_slot(self):
        dialog = self.open_dialog()
        dialog.edit_code.setText("1")
        error = RuntimeError("服务器已扣 1 次，已用 1 次，剩余 1 次。镜像 007 写入失败。")
        with patch("remote_image_dialog.pull_image", side_effect=error), \
                patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dialog.btn_pull.click()
            self.until(lambda: dialog.btn_query.isEnabled())
        self.assertIn(str(error), dialog.log.toPlainText())


class DeviceFileReadTests(unittest.TestCase):
    def test_busy_or_malformed_directory_listing_cannot_pass_preflight(self):
        for reply in (b"", b"\x02", b"\x7fwrong"):
            self.device._send_cmd = lambda _, response=reply: response
            with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                self.device.list_dir("0:/download/")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name) / "file.bin"
        self.output.write_bytes(b"keep")
        self.device = host.DAPLinkDevice()

    def simulate(self, opened, reads=(), closed=b"\x00"):
        self.commands = []
        packets = iter(reads)

        def reply(request):
            self.commands.append(request[0])
            if request[0] == host.CMD_OPEN_READ:
                return opened
            if request[0] == host.CMD_CLOSE_FILE:
                return closed
            self.assertEqual(request[0], host.CMD_READ_DATA)
            return next(packets, b"\x01")

        self.device._send_cmd = reply

    def test_accepts_final_eof_payload_and_legacy_ok_including_empty_files(self):
        for data, replies in ((b"abc", [b"\x00a", b"\x03bc"]),
                              (b"abc", [b"\x00abc"]), (b"", [])):
            with self.subTest(data=data, replies=replies):
                self.simulate(b"\x00" + struct.pack("<I", len(data)), replies)
                self.assertEqual(self.device.pull("0:/test", self.output), len(data))
                self.assertEqual(self.output.read_bytes(), data)
                self.assertEqual(self.commands[-1], host.CMD_CLOSE_FILE)

    def test_malformed_busy_or_truncated_reads_abort_once_and_keep_original_download(self):
        for reply in (b"", b"\x01", b"\x02", b"\x00", b"\x03", b"\x03a", b"\x00abc", b"\x80ab"):
            with self.subTest(reply=reply):
                self.output.write_bytes(b"keep")
                self.simulate(b"\x00\x02\x00\x00\x00", [reply])
                with self.assertRaises(RuntimeError):
                    self.device.pull("0:/test", self.output)
                self.assertEqual(self.commands, [host.CMD_OPEN_READ, host.CMD_READ_DATA, host.CMD_CLOSE_FILE])
                self.assertEqual(self.output.read_bytes(), b"keep")

    def test_bad_open_lengths_release_handle_and_size_never_reports_busy_as_absent(self):
        for opened in (b"\x00", b"\x00" * 4, b"\x00" * 6):
            for operation in (self.device.file_size, lambda path: self.device.pull(path, self.output)):
                with self.subTest(opened=opened, operation=operation):
                    self.simulate(opened)
                    with self.assertRaises(RuntimeError):
                        operation("0:/test")
                    self.assertEqual(self.commands, [host.CMD_OPEN_READ, host.CMD_CLOSE_FILE])
        for opened in (b"", b"\x02", b"\x91"):
            with self.subTest(opened=opened):
                self.simulate(opened)
                with self.assertRaises(RuntimeError):
                    self.device.file_size("0:/test")
        self.simulate(b"\x01")
        self.assertIsNone(self.device.file_size("0:/missing"))

    def test_failed_close_does_not_commit_download_or_verify_size(self):
        for operation in (self.device.file_size, lambda path: self.device.pull(path, self.output)):
            self.simulate(b"\x00" * 5, closed=b"\x01")
            with self.assertRaises(RuntimeError):
                operation("0:/test")
            self.assertEqual(self.output.read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()
