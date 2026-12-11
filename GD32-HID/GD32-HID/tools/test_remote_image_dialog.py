"""镜像推取窗口测试，USB 和 HTTP 边界均由模拟对象代替。"""
import os
import struct
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import daplink_manager as host
import probe_device
from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog, QLineEdit, QMessageBox, QPushButton
from remote_image import RemoteImage


CODE = "001260"
KEY = "private-publisher-credential"
INFO = dict(slot=7, chip="MM32G0001A", desc="Blue board", program_name="007_blue.bin",
            algorithm_name="mm32.bin", channel_b=True, quota_enabled=True, quota_remaining=17,
            checksum=0xA1B2C3D4, program_size=1024, algorithm_size=128, opt_size=16,
            algorithm_sha256="a" * 64, sealed_suite="NXS4",
            revision="0123456789abcdef0123456789abcdef", published_at="2026-11-27T10:05:12Z",
            limit=5, used=2, remaining=3)


class NoUSB:
    def __getattr__(self, name):
        raise AssertionError(f"本地操作访问了 USB：{name}")


def local_image():
    algorithm = struct.pack("<14I", *([0] * 13), 16) + bytes(16)
    return RemoteImage(7, "MM32G0001A", "Blue board", "007_blue.bin", "mm32.bin",
                       True, True, 0, b"local firmware", algorithm)


class RemoteImageDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def until(self, predicate):
        deadline = time.monotonic() + 4
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(predicate(), "等待窗口操作完成超时")

    def test_entry_defaults_to_slot_zero_and_requires_exclusive_access_even_while_offline(self):
        window = host.DAPLinkManager(auto_connect=False)
        self.addCleanup(window.close)
        button = next((b for b in window.findChildren(QPushButton) if b.text() == "云端镜像推取"), None)
        self.assertIsNotNone(button, "主界面缺少云端镜像推取入口")
        self.assertEqual(window.cmb_image.currentData(), 0)
        self.assertTrue(button.isEnabled())
        window._usb_busy = True
        window._update_toolbar_state()
        self.assertFalse(button.isEnabled())
        window._usb_busy = False
        window._connection_job = object()
        try:
            window._update_toolbar_state()
            self.assertTrue(button.isEnabled())
        finally:
            window._connection_job = None
        window.cmb_image.setCurrentIndex(window.cmb_image.findData(99))
        self.assertTrue(button.isEnabled())

    def test_main_pauses_connection_checks_for_dialog_and_releases_device_on_close(self):
        device = Mock()
        device.is_connected.return_value = False
        device.connect.side_effect = ConnectionError('No simulated programmer connected')
        window = host.DAPLinkManager(device=device)
        self.addCleanup(window.close)
        window.cmb_image.setCurrentIndex(window.cmb_image.findData(7))
        opened = []

        def inspect(dialog):
            opened.append((dialog.slot, dialog.device is window.device,
                           window._usb_busy, window.btn_remote_image.isEnabled()))
            window._poll_connection()
            return QDialog.Rejected

        with patch.object(QDialog, "exec_", inspect), patch.object(host, "ConnectionWorker") as poll:
            window.btn_remote_image.click()
        self.assertEqual(opened, [(7, True, True, False)])
        poll.assert_not_called()
        self.assertFalse(window._usb_busy)
        self.assertTrue(window.btn_remote_image.isEnabled())

    def open_dialog(self, build_image=None, device=None, device_publish_quota=None):
        from remote_image_dialog import RemoteImageDialog
        dialog = RemoteImageDialog(7, device if device is not None else NoUSB(),
                                   build_image=build_image, device_publish_quota=device_publish_quota)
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
        self.assertFalse(dialog.btn_publish.isEnabled())
        self.assertTrue(dialog.btn_query.isEnabled())
        self.assertTrue(dialog.btn_pull.isEnabled())
        self.assertIn("加载程序", dialog.btn_publish.toolTip())
        self.assertIn("选择芯片", dialog.btn_publish.toolTip())
        self.assertEqual(dialog.edit_key.echoMode(), QLineEdit.Password)
        gui_thread = threading.get_ident()
        actions = []

        def query(slot, code):
            actions.append((slot, code, threading.get_ident()))
            return dict(INFO, device_display_name="unverified.bin")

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
        for field in ("007", "Blue board", "NX32F001T", "A1B2C3D4",
                      local_time.strftime("%Y-%m-%d %H:%M:%S %z"),
                      "允许 5", "已提取 2", "剩余 3"):
            self.assertIn(field, log)
        self.assertRegex(log, r"程序烧录次数限制\s+17 次")
        self.assertRegex(log, r"主程序\s+blue\.bin\s+密文 SUM32")
        self.assertNotIn("绑定烧录器", log)
        for hidden in ("MM32G0001A", "算法", INFO["algorithm_name"], "OPT", "烧录器显示", "unverified.bin"):
            self.assertNotIn(hidden, log)
        self.assertNotIn(CODE, log)
        self.assertNotIn(KEY, log)
        self.assertTrue(all(line.startswith("[") for line in log.splitlines()))

    def test_remote_address_does_not_reuse_local_key_and_publishes_there(self):
        import remote_image_dialog as remote
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from urllib.parse import urlsplit
        from remote_image_server import create_server
        from image_reader import ImageReader
        from dataclasses import replace
        from test_remote_image import make_image
        from test_remote_image_server import running

        temp = Path(self.enterContext(TemporaryDirectory()))
        local_key = temp / "local.key"
        local_key.write_text("local-only-key", encoding="ascii")
        database = temp / "linux-service.sqlite3"
        self.enterContext(patch("publisher_secret.load_sealing_key", return_value=bytes(range(32))))
        server = create_server("0.0.0.0", 0, database, KEY)
        url = self.enterContext(running(server))
        url = f"http://localhost:{urlsplit(url).port}"
        image = replace(make_image(), slot=7)
        with patch.object(remote, "DEFAULT_KEY_PATH", local_key):
            dialog = remote.RemoteImageDialog(7, NoUSB(), build_image=lambda: image)
            self.addCleanup(dialog.close)
            self.assertEqual(dialog.edit_key.text(), "local-only-key")
            dialog.edit_server.setText(url)
            dialog.edit_code.setText(CODE)
            self.assertEqual(dialog.edit_key.text(), "")
            self.assertFalse(dialog.btn_publish.isEnabled())
            dialog.edit_key.setText(KEY)
            self.assertTrue(dialog.btn_publish.isEnabled())
            dialog.btn_publish.click()
            self.until(lambda: dialog.worker is None)
            self.assertIn("推送成功", dialog.log.toPlainText())
            reader = ImageReader(url)
            info = reader.query(7, CODE)
            self.assertEqual(info["used"], 0)
            received, info = reader.claim(7, CODE, info["revision"])
            self.assertEqual(received.assets["program"][:4], b"NXS4")
            self.assertNotIn("device_id", info)
            self.assertEqual(info["used"], 1)
            dialog.edit_server.setText(remote.DEFAULT_URL)
            self.assertEqual(dialog.edit_key.text(), "local-only-key")

    def test_pull_requires_overwrite_and_charge_confirmation_and_cannot_close_while_busy(self):
        dialog = self.open_dialog()
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        calls = []

        def pull(client, device, slot, code):
            calls.append((device, slot, code))
            entered.set()
            release.wait(3)
            # First-generation stored slots can omit the chip field.
            return dict(INFO, chip="", algorithm_name="MM32SPIN0230-OPT_ext.bin",
                        quota_enabled=False, quota_remaining=0, device_display_name="blue.bin")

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
        log = dialog.log.toPlainText()
        for visible in ("拉取成功", "NX32F002TS", "提取次数", "已提取 2"):
            self.assertIn(visible, log)
        self.assertRegex(log, r"程序烧录次数限制\s+不限次数")
        self.assertRegex(log, r"主程序\s+blue\.bin\s+密文 SUM32")
        for hidden in ("MM32SPIN0230", "算法", "OPT", "烧录器显示"):
            self.assertNotIn(hidden, log)
        self.assertTrue(dialog.close())

    def test_successful_pull_logs_verified_legacy_screen_name_beside_publication(self):
        dialog = self.open_dialog()
        result = dict(INFO, device_display_name="r010203040506.bin")
        with patch("remote_image_dialog.pull_image", return_value=result), \
                patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dialog.btn_pull.click()
            self.until(lambda: dialog.btn_query.isEnabled())
        log = dialog.log.toPlainText()
        self.assertRegex(log, r"主程序\s+blue\.bin\s+密文 SUM32  A1B2C3D4")
        self.assertRegex(log, r"烧录器显示\s+r010203040506\.bin")

    def test_publish_snapshots_local_image_on_gui_thread_and_sends_it_off_thread(self):
        image = local_image()
        threads = []
        def build_image():
            threads.append(threading.get_ident())
            return image
        def publish(package, code, limit):
            threads.append(threading.get_ident())
            return dict(INFO, **package.summary(), limit=limit, used=0, remaining=limit)
        dialog = self.open_dialog(build_image, device_publish_quota=(True, 99))
        self.assertEqual(dialog.cmb_source.currentText(), "已载入的程序")
        dialog.edit_key.setText(KEY)
        dialog.spin_limit.setValue(13)
        with patch("remote_image_dialog.RemoteImageClient") as client:
            client.return_value.publish.side_effect = publish
            dialog.btn_publish.click()
            self.until(lambda: dialog.btn_publish.isEnabled())
            client.return_value.publish.assert_called_once_with(image, CODE, 13)
            client.return_value.claim.assert_not_called()
        self.assertEqual(threads[0], threading.get_ident())
        self.assertNotEqual(threads[1], threads[0])
        log = dialog.log.toPlainText()
        for visible in ("推送成功", "NX32F001T", "允许 13 次", "已提取 0 次", "剩余 13 次"):
            self.assertIn(visible, log)
        self.assertRegex(log, r"程序烧录次数限制\s+0 次")
        self.assertRegex(log, r"主程序\s+blue\.bin\s+密文 SUM32")
        self.assertNotIn("烧录器显示", log)
        for hidden in ("MM32G0001A", "算法", "mm32.bin", "OPT"):
            self.assertNotIn(hidden, log)

    def test_003_key_survives_publish_and_pull_with_shared_0230_algorithm(self):
        from image_tool import unpack_record
        from local_program import LoadedProgram
        from test_remote_image_device import MemoryProbe

        chip = "NX32F003TS"
        image = LoadedProgram("blue.bin", b"variant").as_remote_image(
            7, chip, "Blue board", True, False, 0, None)
        probe = MemoryProbe()
        dialog = self.open_dialog(lambda: image, probe)
        dialog.edit_server.setText("https://nx-writer.invalid")
        dialog.edit_key.setText(KEY)
        dialog.spin_limit.setValue(2)
        publication = {}

        def exchange(action, payload, _headers, _maximum, check):
            if action == "publish":
                summary = payload["summary"]
                self.assertEqual(summary["chip"], chip)
                self.assertEqual(summary["algorithm_name"], "MM32SPIN0230-OPT_ext.bin")
                publication.update(info=dict(summary, published_at=INFO["published_at"],
                                             limit=2, used=0, remaining=2), package=payload["package"])
            info = publication["info"]
            if action == "claim":
                self.assertEqual(payload["revision"], info["revision"])
                reply = dict(publication, info=dict(info, used=1, remaining=1))
            else:
                reply = {"info": info}
            check(reply)
            return reply

        with patch("image_reader.ImageReader._exchange", side_effect=exchange) as transport, \
                patch("publisher_secret.load_sealing_key", return_value=bytes(range(32))), \
                patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            for action, button in (("推送", dialog.btn_publish), ("拉取", dialog.btn_pull)):
                dialog.log.clear()
                button.click()
                self.until(lambda: dialog.worker is None)
                log = dialog.log.toPlainText()
                self.assertIn(f"{action}成功", log)
                self.assertRegex(log, r"芯片\s+NX32F003TS")
                self.assertNotIn("NX32F002TS", log)
        self.assertEqual([call.args[0] for call in transport.call_args_list], ["publish", "query", "claim"])
        self.assertEqual(unpack_record(probe.records[7])["chip"], chip)

    def test_config_error_stays_on_gui_without_network_or_charge(self):
        def build_image():
            raise ValueError("本地程序长度超限")
        dialog = self.open_dialog(build_image, device_publish_quota=(True, 10))
        dialog.edit_key.setText(KEY)
        with patch("remote_image_dialog.RemoteImageClient") as client:
            dialog.btn_publish.click()
            self.assertIsNone(dialog.worker)
            client.assert_not_called()
        self.assertIn("本地程序长度超限", dialog.log.toPlainText())
        self.assertTrue(dialog.btn_publish.isEnabled())

    def test_connection_check_blocks_only_usb_actions(self):
        dialog = self.open_dialog(local_image, device_publish_quota=(True, 5))
        dialog.edit_key.setText(KEY)
        dialog.set_pull_available(False)
        self.assertFalse(dialog.btn_pull.isEnabled())
        self.assertTrue(dialog.btn_query.isEnabled())
        self.assertTrue(dialog.btn_publish.isEnabled())
        with patch.object(QMessageBox, "question") as confirmation:
            dialog._start("pull")
            confirmation.assert_not_called()
        dialog.cmb_source.setCurrentIndex(dialog.cmb_source.findData("device"))
        self.assertFalse(dialog.btn_publish.isEnabled())
        with patch("remote_image_dialog.RemoteImageWorker") as worker:
            dialog._start("publish")
            worker.assert_not_called()
        self.assertTrue(dialog.btn_query.isEnabled())
        dialog.set_pull_available(True)
        self.assertTrue(dialog.btn_pull.isEnabled())
        self.assertTrue(dialog.btn_publish.isEnabled())

    def test_device_source_publishes_saved_content_and_host_quota(self):
        from test_remote_image_device import MemoryProbe
        probe = MemoryProbe()
        probe.add_image(7, data=b"saved device firmware", chip="MM32SPIN0230")
        def publish(image, code, limit):
            return dict(INFO, **image.summary())
        for build in (None, local_image):
            with self.subTest(local_program=build is not None):
                dialog = self.open_dialog(build, probe, (True, 11))
                if build is not None:
                    dialog.cmb_source.setCurrentIndex(dialog.cmb_source.findData("device"))
                self.assertEqual(dialog.cmb_source.currentText(), "烧录器镜像 007")
                dialog.edit_key.setText(KEY)
                with patch("remote_image_dialog.RemoteImageClient") as client:
                    client.return_value.publish.side_effect = publish
                    dialog.btn_publish.click()
                    self.until(lambda: dialog.btn_publish.isEnabled())
                    client.return_value.publish.assert_called_once()
                    image, code, _limit = client.return_value.publish.call_args.args
                self.assertEqual((image.program, image.slot, image.quota_remaining, code),
                                 (b"saved device firmware", 7, 11, CODE))
                log = dialog.log.toPlainText()
                self.assertIn("NX32F002TS", log)
                self.assertRegex(log, r"程序烧录次数限制\s+11 次")
                self.assertNotIn("MM32SPIN0230", log)

    def test_explicit_device_source_does_not_fall_back_when_slot_is_empty(self):
        from test_remote_image_device import MemoryProbe
        dialog = self.open_dialog(local_image, MemoryProbe(), (False, 0))
        dialog.edit_key.setText(KEY)
        dialog.cmb_source.setCurrentIndex(dialog.cmb_source.findData("device"))
        with patch("remote_image_dialog.RemoteImageClient") as client:
            dialog.btn_publish.click()
            self.until(lambda: dialog.btn_publish.isEnabled())
            client.return_value.publish.assert_not_called()
        self.assertIn("007 为空", dialog.log.toPlainText())

    def test_publish_reports_server_failure_without_credentials(self):
        dialog = self.open_dialog(local_image)
        dialog.edit_key.setText(KEY)
        dialog.spin_limit.setValue(13)
        with patch("remote_image_dialog.RemoteImageClient") as client:
            client.return_value.publish.side_effect = ConnectionError(
                f"无法连接镜像服务，提取码={CODE}，发布凭据={KEY}")
            dialog.btn_publish.click()
            self.until(lambda: dialog.btn_publish.isEnabled())
            self.assertEqual(client.call_args.kwargs["publisher_key"], KEY)
        log = dialog.log.toPlainText()
        self.assertIn("无法连接镜像服务", log)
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
            if request[0] == probe_device.CMD_OPEN_READ:
                return opened
            if request[0] == probe_device.CMD_CLOSE_FILE:
                return closed
            self.assertEqual(request[0], probe_device.CMD_READ_DATA)
            return next(packets, b"\x01")

        self.device._send_cmd = reply

    def test_accepts_final_eof_payload_and_legacy_ok_including_empty_files(self):
        for data, replies in ((b"abc", [b"\x00a", b"\x03bc"]),
                              (b"abc", [b"\x00abc"]), (b"", [])):
            with self.subTest(data=data, replies=replies):
                self.simulate(b"\x00" + struct.pack("<I", len(data)), replies)
                self.assertEqual(self.device.pull("0:/test", self.output), len(data))
                self.assertEqual(self.output.read_bytes(), data)
                self.assertEqual(self.commands[-1], probe_device.CMD_CLOSE_FILE)

    def test_malformed_busy_or_truncated_reads_abort_once_and_keep_original_download(self):
        for reply in (b"", b"\x01", b"\x02", b"\x00", b"\x03", b"\x03a", b"\x00abc", b"\x80ab"):
            with self.subTest(reply=reply):
                self.output.write_bytes(b"keep")
                self.simulate(b"\x00\x02\x00\x00\x00", [reply])
                with self.assertRaises(RuntimeError):
                    self.device.pull("0:/test", self.output)
                self.assertEqual(self.commands, [probe_device.CMD_OPEN_READ, probe_device.CMD_READ_DATA, probe_device.CMD_CLOSE_FILE])
                self.assertEqual(self.output.read_bytes(), b"keep")

    def test_bad_open_lengths_release_handle_and_size_never_reports_busy_as_absent(self):
        for opened in (b"\x00", b"\x00" * 4, b"\x00" * 6):
            for operation in (self.device.file_size, lambda path: self.device.pull(path, self.output)):
                with self.subTest(opened=opened, operation=operation):
                    self.simulate(opened)
                    with self.assertRaises(RuntimeError):
                        operation("0:/test")
                    self.assertEqual(self.commands, [probe_device.CMD_OPEN_READ, probe_device.CMD_CLOSE_FILE])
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
