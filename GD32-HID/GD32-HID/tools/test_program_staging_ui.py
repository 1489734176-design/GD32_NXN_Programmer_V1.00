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
        self.assertEqual(label, f'文件名：{self.file.name}')
        self.assertEqual(window.lbl_flash_size.text(), '—')
        self.assertEqual(window.lbl_flash_used.text(), '3 字节')
        self.assertEqual(window.lbl_file_checksum.text(), '0x00000126')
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

    def test_default_slot_zero_uses_cached_bytes_and_settings_only_in_temp_files(self):
        window = self.window
        self.assertEqual(window.cmb_image.currentText(), '000')
        self.assertEqual(window.btn_inject_program.text(), '下载到 000 号镜像')
        self.load(self.file)
        window.cmb_chip.setCurrentText("NX32F001T")
        self.assertEqual(window.lbl_flash_size.text(), '16,384 字节')
        window.chk_quota.setChecked(True)
        window.spin_quota.setValue(19)
        window.chk_channel_b.setChecked(True)
        opt = bytes(window._build_opt_bytes())
        self.file.unlink()
        window.btn_connect.trigger()
        self.until(window.btn_inject_program.isEnabled)
        written_files = []
        original = window.device.push

        def record(local_path, remote_path, callback=None):
            path = Path(local_path)
            written_files.append((path, path.read_bytes(), remote_path))
            return original(local_path, remote_path, callback)

        with patch.object(window.device, "push", side_effect=record), \
                patch.object(QFileDialog, "getOpenFileName", side_effect=AssertionError("重复选择文件")):
            window.btn_inject_program.click()
            self.until(lambda: not window.import_in_progress)
        self.assertFalse(self.warning.called, self.warning.call_args)
        self.assertEqual([contents for _, contents, _ in written_files], [b"abc", opt])
        self.assertEqual(written_files[1][2], written_files[0][2][:-4] + "_opt.bin")
        self.assertFalse(any(path.parent.exists() for path, _, _ in written_files))
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertEqual(self.usb.requests(host.CMD_SET_BURN_QUOTA)[0][1:6], b"\x01\x13\x00\x00\x00")
        prepare = self.usb.requests(host.CMD_PREPARE_DOWNLOAD)[-1]
        self.assertEqual(prepare[1], 15)
        self.assertTrue(prepare[6:].startswith(b'000_'))
        self.assertEqual(self.usb.images[0][1], prepare)
        self.assertEqual(window.loaded_program.data, b"abc")

    def test_remote_actions_open_without_a_program_and_build_only_on_publish(self):
        window = self.window
        with patch("remote_image_dialog.RemoteImageDialog") as factory:
            dialog = factory.return_value
            dialog.last_pull = None
            window.btn_remote_image.click()
            self.assertEqual(factory.call_args.args[0], 0)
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

    def test_loading_another_source_updates_the_flash_summary(self):
        window = self.window
        self.load(self.file)
        window.cmb_chip.setCurrentText("NX32F001T")
        window.btn_connect.trigger()
        self.until(window.btn_inject_program.isEnabled)
        window.btn_inject_program.click()
        self.until(lambda: not window.import_in_progress)
        self.assertFalse(self.warning.called, self.warning.call_args)
        prepare, = self.usb.requests(host.CMD_PREPARE_DOWNLOAD)
        self.assertEqual(int.from_bytes(prepare[2:6], 'little'), 0x126)
        other = self.directory / "different.bin"
        other.write_bytes(b"\xff")
        self.load(other)
        self.assertEqual(window.loaded_program.data, b"\xff")
        self.assertEqual(window.lbl_flash_used.text(), '1 字节')
        self.assertEqual(window.lbl_file_checksum.text(), '0x000000FF')

    def test_numbered_opt_names_and_quota_are_scoped_to_the_selected_slot(self):
        window = self.window
        window.cmb_chip.setCurrentText("NX32F001T")
        window.btn_connect.trigger()
        self.until(window._can_use_usb)
        for slot, source_name in ((0, 'Board.BIN'), (85, 'Board.BIN'),
                                  (99, 'board.rev2-' + 'x' * 30 + '.bin')):
            with self.subTest(slot=slot):
                window.cmb_image.setCurrentIndex(window.cmb_image.findData(slot))
                self.assertEqual(window.btn_inject_program.text(), f'下载到 {slot:03d} 号镜像')
                source = self.directory / source_name
                source.write_bytes(b"data")
                self.load(source)
                self.warning.reset_mock()
                self.usb.packets.clear()
                window.btn_inject_program.click()
                self.until(lambda: not window.import_in_progress)
                self.assertFalse(self.warning.called, self.warning.call_args)
                writes = self.usb.requests(host.CMD_OPEN_WRITE)
                main, opt = [p.rsplit(b"/", 1)[-1] for p in writes if p[5:].startswith(b"0:/download/bin/")]
                self.assertTrue(main.startswith(f'{slot:03d}_'.encode('ascii')))
                self.assertEqual(main.count(b"."), 1)
                self.assertEqual(opt, main[:-4] + b"_opt.bin")
                self.assertLessEqual(len(opt), 32)
                self.assertEqual(self.usb.requests(host.CMD_SET_BURN_QUOTA)[0][6:], main)
                self.assertEqual(self.usb.images[slot][1][6:], main)
                self.assertEqual(source.read_bytes(), b"data")
                self.assertIn(f'镜像 {slot:03d}', self.information.call_args.args[2])
        self.assertEqual(set(self.usb.images), {0, 85, 99})

    def test_failed_worker_start_releases_temporary_inputs_and_allows_retry(self):
        window = self.window
        self.load(self.file)
        window.cmb_chip.setCurrentText("NX32F002TS")
        window.btn_connect.trigger()
        self.until(window.btn_inject_program.isEnabled)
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
        window.btn_inject_program.click()
        self.until(lambda: not window.import_in_progress)
        self.assertEqual(len(self.usb.requests(host.CMD_PREPARE_DOWNLOAD)), 1)

    def test_opt_import_updates_preview_and_fields_without_writing_to_device(self):
        window = self.window
        window.cmb_chip.setCurrentText('NX32F002TS')
        self.assertEqual(window.lbl_flash_size.text(), '32,768 字节')
        window.btn_opt_page.trigger()
        self.assertIs(window.pages.currentWidget(), window.opt_page)
        source = self.directory / 'custom_opt.bin'
        valid = bytes.fromhex('7F 80 5F A0 7F 80 FE 01 FD 02')
        source.write_bytes(valid)
        with patch.object(QFileDialog, 'getOpenFileName', return_value=(str(source), '')):
            window.btn_opt_load.click()
            self.warning.assert_not_called()
            self.assertEqual(bytes.fromhex(window.lbl_opt_preview.text()), valid)
            self.assertEqual(window._build_opt_bytes(), valid)
            for field, value in (('RPO', 127), ('BOOT0SEL', 0), ('nBOOT0', 1),
                                 ('Data0_bit7', 0), ('Data1_bit0', 0), ('WRP0_bit1', 0)):
                self.assertEqual(window._get_field_value(field), value, field)
            self.assertEqual(source.read_bytes(), valid)
            for invalid in (valid[:-1], valid + b'\xff', b'\x7f\xff' + valid[2:],
                            b'\x12\xed' + valid[2:], valid[:2] + b'\x57\xa8' + valid[4:]):
                with self.subTest(invalid=invalid):
                    self.warning.reset_mock()
                    source.write_bytes(invalid)
                    window.btn_opt_load.click()
                    self.warning.assert_called_once()
                    self.assertEqual(window._build_opt_bytes(), valid)
                    self.assertEqual(bytes.fromhex(window.lbl_opt_preview.text()), valid)
        self.load(self.file)
        self.assertIs(window.pages.currentWidget(), window.main_page)
        self.assertTrue(window.btn_main_page.isChecked())
        self.assertFalse(window.btn_opt_page.isChecked())
        self.assertEqual(window._build_remote_image(0).opt, valid)
        window.chk_opt.setChecked(False)
        self.assertIsNone(window._build_remote_image(0).opt)
        self.assertEqual(window._build_opt_bytes(), valid)
        self.discovery.assert_not_called()

    def test_opt_state_is_per_chip_and_reset_or_relaunch_use_defaults(self):
        window = self.window
        window.cmb_chip.setCurrentText('NX32F002TS')
        defaults_002 = window._build_opt_bytes()
        window.btn_opt_page.trigger()
        window._opt_widgets['RPO'].setCurrentIndex(1)
        window._opt_widgets['Data0_bit0'].click()
        window.chk_opt.click()
        edited_002 = window._build_opt_bytes()
        self.assertNotEqual(edited_002, defaults_002)
        self.assertFalse(window.chk_opt.isChecked())
        window.btn_main_page.trigger()

        window.cmb_chip.setCurrentText('NX32F001T')
        self.assertTrue(window.chk_opt.isChecked())
        window._opt_widgets['WRP0_bit0'].click()
        edited_001 = window._build_opt_bytes()
        window.cmb_chip.setCurrentText('NX32F002TS')
        self.assertEqual(window._build_opt_bytes(), edited_002)
        self.assertFalse(window.chk_opt.isChecked())
        window.btn_opt_page.trigger()
        window.btn_opt_reset.click()
        self.assertEqual(bytes.fromhex(window.lbl_opt_preview.text()), defaults_002)
        self.assertFalse(window.chk_opt.isChecked())
        window.btn_main_page.trigger()
        window.cmb_chip.setCurrentText('NX32F001T')
        self.assertEqual(window._build_opt_bytes(), edited_001)
        window.cmb_chip.setCurrentText('NX32F002TS')
        self.assertEqual(window._build_opt_bytes(), defaults_002)
        self.assertFalse(window.chk_opt.isChecked())

        reopened = host.DAPLinkManager()
        self.addCleanup(reopened.close)
        reopened.cmb_chip.setCurrentText('NX32F002TS')
        self.assertEqual(reopened._build_opt_bytes(), defaults_002)
        self.assertTrue(reopened.chk_opt.isChecked())
        reopened.cmb_chip.setCurrentText('NX32F001T')
        self.assertNotEqual(reopened._build_opt_bytes(), edited_001)
        self.discovery.assert_not_called()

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
