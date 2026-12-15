"""NX Writer 两步载入和注入。设备连接与文件选择均由测试控制。"""
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import daplink_manager as host
import image_tool as table
import probe_device as wire
from note_font import NAME_DIR, build_filename
from test_host_reconnect import SimulatedUSB, TEST_KEY, assert_sealed_install
from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QFileDialog, QMessageBox


class ProgramStagingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.directory / "试制 board.bin"
        self.file.write_bytes(b"abc")
        self.usb = SimulatedUSB()
        self.discovery = self.enterContext(patch.object(wire.usb.core, "find", side_effect=self.usb.find))
        self.enterContext(patch.object(wire.usb.util, "dispose_resources"))
        self.enterContext(patch("publisher_secret.load_sealing_key", return_value=TEST_KEY))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.information = self.enterContext(patch.object(QMessageBox, "information"))
        self.window = host.DAPLinkManager(auto_connect=False)
        self.addCleanup(self.window.close)

    def use_automatic_connection(self, **kwargs):
        self.assertTrue(self.window.close())
        self.window = host.DAPLinkManager(**kwargs)
        self.addCleanup(self.window.close)
        return self.window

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

    def test_0230_packages_have_distinct_selector_keys_and_use_the_same_opt_and_algorithm(self):
        window = self.window
        self.load(self.file)
        images = []
        for label, model, pins in (("NX32F002TS", "MM32SPIN0230", 28),
                                   ("NX32F003TS", "NX32F003TS", 24)):
            window.cmb_chip.setCurrentText(label)
            self.assertEqual(window.cmb_chip.currentText(), label)
            self.assertEqual(window.cmb_chip.currentData(), model)
            self.assertEqual(window.cmb_chip.currentData(Qt.ToolTipRole), f"{pins} 引脚")
            self.assertEqual(window.lbl_flash_size.text(), "32,768 字节")
            window.chk_opt.setChecked(True)
            image = window._build_remote_image(0)
            self.assertEqual(image.chip, model)
            images.append(image)
        legacy, variant = images
        self.assertEqual(variant.algorithm_name, legacy.algorithm_name)
        self.assertEqual(variant.algorithm, legacy.algorithm)
        self.assertTrue(variant.opt)
        self.assertEqual(variant.opt, legacy.opt)

    def test_all_models_start_with_read_protection_and_100_burns(self):
        window = self.window
        self.load(self.file)
        for model in ('NX32F001T', 'NX32F002TS', 'NX32F003TS'):
            with self.subTest(model=model):
                window.cmb_chip.setCurrentText(model)
                image = window._build_remote_image(0)
                self.assertEqual((image.quota_enabled, image.quota_remaining), (True, 100))
                self.assertEqual(image.opt[:2], bytes.fromhex('7F 80'))
                self.assertEqual(window._get_field_value('RPO'), 127)
                window._opt_widgets['RPO'].setCurrentIndex(0)
                self.assertEqual(window._build_remote_image(0).opt[:2], bytes.fromhex('A5 5A'))
                window.btn_opt_reset.click()
                self.assertEqual(window._build_remote_image(0).opt, image.opt)

    def test_nodisk_download_only_shows_brief_status_and_reports_errors(self):
        window = self.use_automatic_connection(no_disk=True)
        self.assertIsNone(window.btn_disk)
        self.assertIsNone(window.btn_firmware_upload)
        self.assertNotIn('上传升级文件', [a.text() for a in window.toolbar.actions()])
        self.load(self.file)
        window.cmb_chip.setCurrentText('NX32F001T')
        self.until(window.btn_inject_program.isEnabled)
        bar = window.statusBar()
        self.assertEqual(bar.currentMessage(), '')
        messages = []
        bar.messageChanged.connect(messages.append)
        window.btn_inject_program.click()
        self.assertFalse(window.spin_quota.isEnabled())
        self.until(lambda: not window.import_in_progress)
        self.assertEqual(messages, ['进行中', '完成'])
        self.assertFalse(bar.toolTip() or window.progress.toolTip())
        self.assertEqual(self.usb.requests(wire.CMD_SET_BURN_QUOTA)[0][1:6], bytes([1, 100, 0, 0, 0]))
        window._show_connected()
        self.assertEqual(bar.currentMessage(), '完成')
        with patch.object(host.LocalImageWorker, 'start', side_effect=OSError('无法启动线程')):
            window.btn_inject_program.click()
        self.assertEqual(bar.currentMessage(), '失败')
        self.assertIn('无法启动线程', self.warning.call_args.args[2])

    def test_nodisk_cloud_status_tracks_only_confirmed_transfers(self):
        import remote_image_dialog as remote
        window = self.use_automatic_connection(no_disk=True)
        self.until(window._can_use_usb)
        messages = []
        window.statusBar().messageChanged.connect(messages.append)

        def session(dialog):
            dialog.edit_code.setText('1234')
            dialog.edit_key.setText('test')
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.No):
                dialog.btn_pull.click()
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
                for button in (dialog.btn_query, dialog.btn_publish, dialog.btn_pull):
                    button.click()
                    self.until(lambda: dialog.worker is None)

        def simulate(worker):
            if worker.action == 'pull':
                worker.error = '写入失败'

        with patch.object(remote.RemoteImageDialog, 'exec_', session), \
                patch.object(remote.RemoteImageWorker, 'run', simulate):
            window.btn_remote_image.click()
        self.assertEqual(messages, ['进行中', '完成', '进行中', '失败'])

    def test_default_slot_zero_seals_cached_bytes_and_settings_in_memory(self):
        window = self.use_automatic_connection()
        self.assertEqual(window.edit_image.text(), '0')
        self.assertEqual(window.btn_inject_program.text(), '下载到 000 号镜像')
        self.load(self.file)
        window.cmb_chip.setCurrentText("NX32F001T")
        self.assertEqual(window.lbl_flash_size.text(), '16,384 字节')
        window.spin_quota.setValue(19)
        window.chk_channel_b.setChecked(True)
        image = window._build_remote_image(0)
        self.file.unlink()
        self.until(window.btn_inject_program.isEnabled)
        with patch.object(window.device, "push", side_effect=AssertionError("不应从临时文件上传")), \
                patch.object(tempfile, "TemporaryDirectory", side_effect=AssertionError("不应暂存明文")), \
                patch.object(QFileDialog, "getOpenFileName", side_effect=AssertionError("重复选择文件")):
            window.btn_inject_program.click()
            self.until(lambda: not window.import_in_progress)
        self.assertFalse(self.warning.called, self.warning.call_args)
        rec = assert_sealed_install(self, self.usb, image)
        self.assertEqual(self.usb.storage.files[NAME_DIR + rec['bin']], build_filename(self.file.name, table.sum32(b'abc')))
        self.assertEqual(self.usb.requests(wire.CMD_SET_BURN_QUOTA),
                         [bytes([wire.CMD_SET_BURN_QUOTA, 1, 19, 0, 0, 0]) + rec['bin'].encode('ascii')])
        self.assertEqual(list(self.directory.iterdir()), [])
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
            window.spin_quota.setValue(0)
            window.chk_channel_b.setChecked(True)
            window.edit_image_desc.setText("Rev A")
            self.file.unlink()
            window.btn_remote_image.click()
            builder = factory.call_args.kwargs["build_image"]
            image = builder()
        self.assertEqual((image.slot, image.program, image.chip, image.desc), (0, b"abc", "MM32G0001A", "Rev A"))
        self.assertEqual((image.channel_b, image.quota_enabled, image.quota_remaining), (True, True, 1))
        self.assertEqual(image.opt, bytes(window._build_opt_bytes()))
        self.discovery.assert_not_called()

    def test_loading_another_source_updates_the_flash_summary(self):
        window = self.use_automatic_connection()
        self.load(self.file)
        window.cmb_chip.setCurrentText("NX32F001T")
        self.until(window.btn_inject_program.isEnabled)
        window.btn_inject_program.click()
        self.until(lambda: not window.import_in_progress)
        self.assertFalse(self.warning.called, self.warning.call_args)
        committed = assert_sealed_install(self, self.usb, window._build_remote_image(0))
        self.assertEqual(self.usb.storage.files[NAME_DIR + committed['bin']], build_filename(self.file.name, 0x126))
        other = self.directory / "different.bin"
        other.write_bytes(b"\xff")
        self.load(other)
        self.assertEqual(window.loaded_program.data, b"\xff")
        self.assertEqual(window.lbl_flash_used.text(), '1 字节')
        self.assertEqual(window.lbl_file_checksum.text(), '0x000000FF')

    def test_numbered_opt_names_and_quota_are_scoped_to_the_selected_slot(self):
        window = self.use_automatic_connection()
        window.cmb_chip.setCurrentText("NX32F001T")
        self.until(window._can_use_usb)
        for slot, source_name in ((0, 'Board.BIN'), (85, 'Board.BIN'),
                                  (99, 'board.rev2-' + 'x' * 30 + '.bin')):
            with self.subTest(slot=slot):
                window.edit_image.setValue(slot)
                self.assertEqual(window.btn_inject_program.text(), f'下载到 {slot:03d} 号镜像')
                source = self.directory / source_name
                source.write_bytes(b"data")
                self.load(source)
                self.warning.reset_mock()
                self.usb.packets.clear()
                window.btn_inject_program.click()
                self.until(lambda: not window.import_in_progress)
                self.assertFalse(self.warning.called, self.warning.call_args)
                rec = assert_sealed_install(self, self.usb, window._build_remote_image(slot))
                self.assertLessEqual(len(table.opt_name_for(rec['bin'])), 32)
                self.assertEqual(self.usb.requests(wire.CMD_SET_BURN_QUOTA)[0][6:], rec['bin'].encode('ascii'))
                self.assertEqual(source.read_bytes(), b"data")
                self.assertIn(f'镜像 {slot:03d}', self.information.call_args.args[2])
        self.assertEqual({i for i in range(table.IMAGE_SLOTS) if self.usb.record(i)['valid']}, {0, 85, 99})

    def test_failed_worker_start_leaves_no_writes_and_allows_retry(self):
        window = self.use_automatic_connection()
        self.load(self.file)
        window.cmb_chip.setCurrentText("NX32F002TS")
        self.until(window.btn_inject_program.isEnabled)
        with patch.object(host.LocalImageWorker, "start", side_effect=OSError("无法启动线程")):
            window._on_inject_program()
        self.warning.assert_called_once()
        self.assertIn('无法启动线程', self.warning.call_args.args[2])
        self.assertTrue(window.btn_inject_program.isEnabled())
        self.assertFalse(window._usb_busy or window.import_in_progress)
        self.assertFalse(self.usb.requests(wire.CMD_OPEN_WRITE))
        self.warning.reset_mock()
        window.btn_inject_program.click()
        self.until(lambda: not window.import_in_progress)
        self.warning.assert_not_called()
        self.assertEqual(len(self.usb.requests(table.CMD_IMAGE_COMMIT)), 1)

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
        window._opt_widgets['RPO'].setCurrentIndex(0)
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

        reopened = host.DAPLinkManager(auto_connect=False)
        self.addCleanup(reopened.close)
        reopened.cmb_chip.setCurrentText('NX32F002TS')
        self.assertEqual(reopened._build_opt_bytes(), defaults_002)
        self.assertTrue(reopened.chk_opt.isChecked())
        reopened.cmb_chip.setCurrentText('NX32F001T')
        self.assertNotEqual(reopened._build_opt_bytes(), edited_001)
        self.discovery.assert_not_called()

    def test_pending_probe_allows_local_work_but_reserves_usb_until_finished(self):
        window = self.use_automatic_connection()
        self.until(window._can_use_usb)
        self.load(self.file)
        window.cmb_chip.setCurrentText("NX32F001T")
        window.edit_image.setValue(99)
        self.usb.hold_command = wire.CMD_GET_STATUS
        window._poll_connection()
        self.until(self.usb.held.is_set)
        try:
            self.assertFalse(window.btn_inject_program.isEnabled())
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

    def test_startup_discovery_does_not_assign_a_new_target_to_an_open_dialog(self):
        self.usb.hold_command = wire.CMD_GET_STATUS
        window = self.use_automatic_connection()
        try:
            self.until(self.usb.held.is_set)
            with patch("remote_image_dialog.RemoteImageDialog") as factory:
                dialog = factory.return_value

                def session():
                    self.usb.release.set()
                    self.until(lambda: window._connection_job is None)

                dialog.exec_.side_effect = session
                window.btn_remote_image.click()
                dialog.set_pull_available.assert_called_once_with(False)
            self.assertTrue(window._can_use_usb())
        finally:
            self.usb.release.set()
            self.until(lambda: window._connection_job is None)


if __name__ == "__main__":
    unittest.main()
