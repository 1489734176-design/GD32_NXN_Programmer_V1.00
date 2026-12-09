"""NX Writer 两步载入和注入。设备连接与文件选择均由测试控制。"""
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import daplink_manager as host
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QFileDialog, QMessageBox
from test_host_reconnect import SimulatedUSB


class ProgramStagingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.directory / "试制 board.bin"
        self.file.write_bytes(b"abc")
        self.usb = SimulatedUSB()
        self.discovery = self.enterContext(patch.object(host.usb.core, "find", side_effect=self.usb.find))
        self.enterContext(patch.object(host.usb.util, "dispose_resources"))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.information = self.enterContext(patch.object(QMessageBox, "information"))
        self.window = host.DAPLinkManager()
        self.addCleanup(self.window.close)

    def until(self, condition):
        deadline = time.monotonic() + 4
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(condition())

    def load(self, path):
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(path), "")):
            self.window.btn_load_program.trigger()

    def test_load_offline_replaces_only_a_valid_snapshot_and_displays_source(self):
        window = self.window
        self.assertTrue(window.btn_load_program.isEnabled())
        self.assertFalse(window.btn_inject_program.isEnabled())
        self.load(self.file)
        label = window.lbl_loaded_program.text()
        self.assertIn(self.file.name, label)
        self.assertIn("3", label)
        self.assertEqual(window.loaded_program.data, b"abc")
        self.assertFalse(window.btn_inject_program.isEnabled())
        self.assertTrue(window.cmb_chip.isEnabled())
        self.file.write_bytes(b"changed")
        self.load("")
        self.load(self.directory / "missing.bin")
        self.assertTrue(self.warning.called)
        self.assertEqual(window.lbl_loaded_program.text(), label)
        self.assertEqual(window.loaded_program.data, b"abc")
        self.discovery.assert_not_called()
        self.assertEqual(list(self.directory.iterdir()), [self.file])

    def test_ordinary_injection_uses_cached_bytes_and_current_settings_only_in_temp_files(self):
        window = self.window
        self.load(self.file)
        window.cmb_chip.setCurrentText("NX32F001T")
        window.chk_quota.setChecked(True)
        window.spin_quota.setValue(19)
        window.chk_channel_b.setChecked(True)
        opt = bytes(window._build_opt_bytes())
        self.file.unlink()
        window.btn_connect.trigger()
        self.until(lambda: window.btn_inject_program.isEnabled() and window.remote_tree.topLevelItemCount())
        written_files = []
        original = window.device.push

        def record(local_path, remote_path, callback=None):
            path = Path(local_path)
            written_files.append((path, path.read_bytes(), remote_path))
            return original(local_path, remote_path, callback)

        with patch.object(window.device, "push", side_effect=record), \
                patch.object(QFileDialog, "getOpenFileName", side_effect=AssertionError("重复选择文件")):
            window.btn_inject_program.trigger()
            self.until(lambda: not window.import_in_progress)
        self.assertFalse(self.warning.called, self.warning.call_args)
        self.assertEqual([contents for _, contents, _ in written_files], [b"abc", opt])
        self.assertEqual(written_files[1][2], written_files[0][2][:-4] + "_opt.bin")
        self.assertFalse(any(path.parent.exists() for path, _, _ in written_files))
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertEqual(self.usb.requests(host.CMD_SET_BURN_QUOTA)[0][1:6], b"\x01\x13\x00\x00\x00")
        self.assertEqual(self.usb.requests(host.CMD_PREPARE_DOWNLOAD)[-1][1], 7)
        self.assertEqual(window.loaded_program.data, b"abc")

    def test_remote_actions_open_without_a_program_and_build_only_on_publish(self):
        window = self.window
        window.cmb_image.setCurrentText("000")
        with patch("remote_image_dialog.RemoteImageDialog") as factory:
            dialog = factory.return_value
            dialog.last_pull = None
            window.btn_remote_image.click()
            self.assertIsNone(factory.call_args.kwargs["build_image"])
            self.load(self.file)
            window.cmb_chip.setCurrentText("NX32F001T")
            window.chk_quota.setChecked(True)
            window.spin_quota.setValue(0)
            window.chk_channel_b.setChecked(True)
            window.edit_image_desc.setText("Rev A")
            self.file.unlink()
            window.btn_remote_image.click()
            builder = factory.call_args.kwargs["build_image"]
            image = builder()
        self.assertEqual((image.slot, image.program, image.chip, image.desc), (0, b"abc", "MM32G0001A", "Rev A"))
        self.assertEqual((image.channel_b, image.quota_enabled, image.quota_remaining), (True, True, 0))
        self.assertEqual(image.opt, bytes(window._build_opt_bytes()))
        self.discovery.assert_not_called()

    def test_loading_another_source_keeps_last_device_confirmed_checksum(self):
        window = self.window
        self.load(self.file)
        window.cmb_chip.setCurrentText("NX32F001T")
        window.btn_connect.trigger()
        self.until(lambda: window.btn_inject_program.isEnabled() and window.remote_tree.topLevelItemCount())
        window.btn_inject_program.trigger()
        self.until(lambda: not window.import_in_progress)
        self.assertIn("00000126", window.lbl_checksum.text())
        other = self.directory / "different.bin"
        other.write_bytes(b"\xff")
        self.load(other)
        self.assertEqual(window.loaded_program.data, b"\xff")
        self.assertIn("00000126", window.lbl_checksum.text())

    def test_ordinary_opt_names_match_firmware_lookup_and_quota_without_source_changes(self):
        window = self.window
        window.cmb_chip.setCurrentText("NX32F001T")
        window.btn_connect.trigger()
        self.until(lambda: window.remote_tree.topLevelItemCount())
        names = {}
        cases = ("Board.BIN", "a" * 24 + ".bin", "board.rev2.bin", "board_rev2.bin",
                 "board_OPT.bin", "x" * 31 + "a.bin", "x" * 31 + "b.bin", "board.rev2.bin")
        for source_name in cases:
            with self.subTest(source=source_name):
                source = self.directory / source_name
                source.write_bytes(b"data")
                self.load(source)
                self.warning.reset_mock()
                self.usb.packets.clear()
                window.btn_inject_program.trigger()
                self.until(lambda: not window.import_in_progress)
                self.assertFalse(self.warning.called, self.warning.call_args)
                writes = [p[5:] for p in self.usb.requests(host.CMD_OPEN_WRITE)]
                main, opt = [path.rsplit(b"/", 1)[-1] for path in writes
                             if path.startswith(b"0:/download/bin/")]
                self.assertEqual(main.count(b"."), 1)
                self.assertEqual(opt, main.partition(b".")[0] + b"_opt.bin")
                self.assertLessEqual(len(opt), 32)
                self.assertFalse(main.lower().endswith(b"_opt.bin"))
                self.assertEqual(self.usb.requests(host.CMD_SET_BURN_QUOTA)[0][6:], main)
                self.assertEqual(self.usb.requests(host.CMD_PREPARE_DOWNLOAD)[0][6:], main)
                self.assertEqual(source.read_bytes(), b"data")
                if source_name in ("Board.BIN", "a" * 24 + ".bin", "board_rev2.bin"):
                    self.assertEqual(main.decode(), source.stem + ".bin")
                else:
                    self.assertIn(main.decode(), self.information.call_args.args[2])
                if source_name in names:
                    self.assertEqual(names[source_name], main)
                names[source_name] = main
        self.assertEqual(len(set(names.values())), len(names))

    def test_failed_worker_start_releases_temporary_inputs_and_allows_retry(self):
        window = self.window
        self.load(self.file)
        window.cmb_chip.setCurrentText("NX32F002TS")
        window.btn_connect.trigger()
        self.until(lambda: window.btn_inject_program.isEnabled() and window.remote_tree.topLevelItemCount())
        paths = []

        def fail_start(worker):
            paths.extend((worker.program_path, worker.opt_path))
            raise OSError("无法启动线程")

        with patch.object(host.ImportWorker, "start", fail_start):
            window._on_inject_program()
        self.assertTrue(self.warning.called)
        self.assertTrue(window.btn_inject_program.isEnabled())
        self.assertTrue(paths)
        self.assertFalse(any(path.parent.exists() for path in paths))
        window.btn_inject_program.trigger()
        self.until(lambda: not window.import_in_progress)
        self.assertEqual(len(self.usb.requests(host.CMD_PREPARE_DOWNLOAD)), 1)

    def test_pending_reconnection_allows_local_work_but_reserves_usb_until_finished(self):
        window = self.window
        self.load(self.file)
        window.cmb_chip.setCurrentText("NX32F001T")
        window.cmb_image.setCurrentText("099")
        self.usb.hold_command = host.CMD_GET_STATUS
        window.btn_connect.trigger()
        self.until(self.usb.held.is_set)
        try:
            self.assertTrue(window.btn_remote_image.isEnabled())
            with patch("remote_image_dialog.RemoteImageDialog") as factory:
                dialog = factory.return_value
                dialog.last_pull = None
                accessed = []

                def session():
                    accessed.append(factory.call_args.kwargs["build_image"]().slot)
                    self.usb.release.set()
                    self.until(lambda: window._connection_job is None)

                dialog.exec_.side_effect = session
                window.btn_remote_image.click()
                self.assertEqual(accessed, [99])
                self.assertEqual([call.args for call in dialog.set_pull_available.call_args_list], [(False,), (True,)])
            self.until(lambda: not window._usb_busy)
            self.assertEqual(window.lbl_status_text.text(), "已连接")
        finally:
            self.usb.release.set()
            self.until(lambda: window._connection_job is None and not window._usb_busy)


if __name__ == "__main__":
    unittest.main()
