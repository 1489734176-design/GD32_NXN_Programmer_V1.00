"""Storage initialization: simulated WinUSB, fixture key and offscreen UI only."""
import hmac
import os
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import publisher_wipe as wipe


IDENTITY = ('serial', '012345abcdef')
OTHER = ('serial', 'fedcba543210')
KEY, NONCE = bytes(range(32)), bytes(range(32, 64))
TAG = hmac.digest(KEY, b'NX Writer storage wipe v1' + NONCE, 'sha256')


def blank_layout(path):
    return {
        '0:/': [('DIR', 'DOWNLOAD'), ('DIR', 'SYSTEM'), ('DIR', 'UPDATE')],
        '0:/system/': [('FILE', 'burnquota.chk'), ('FILE', 'WIPE.OK')], '0:/update/': [],
        '0:/download/': [('DIR', n) for n in ('bin', 'firmware', 'name', 'note')],
        **{f'0:/download/{n}/': [] for n in ('bin', 'firmware', 'name', 'note')},
    }[path]


class WipeProtocolTests(unittest.TestCase):
    def setUp(self):
        self.d = Mock(identity=IDENTITY, dev=IDENTITY, _command_lock=threading.RLock())
        self.d.is_connected.return_value = True
        self.d._identity.side_effect = lambda handle: handle
        self.d._send_cmd.side_effect = [b'\0' + NONCE, b'\0']
        self.d.firmware_update_state.return_value = {'main_page': True}
        self.d.get_burn_quota.return_value = dict(fault=False, enabled=False, remaining=0)
        self.d.image_info.return_value = dict(flags=0, seq=0, current=0xff)
        self.d.list_dir.side_effect = blank_layout
        self.d.get_free.return_value = dict(free_kb=16208, total_kb=16240)
        self.logo = wipe.LOGO.read_bytes()
        self.d.push_bytes.return_value = len(self.logo)
        self.d.pull_bytes.side_effect = lambda path, maximum: {
            '0:/system/wipe.ok': NONCE, wipe.LOGO_DEST: self.logo,
        }[path]
        self.key = self.enterContext(patch.object(wipe, 'load_sealing_key', return_value=KEY))
        clock = self.enterContext(patch.object(wipe, 'time'))
        clock.monotonic.side_effect = iter(range(50))
        self.log = Mock()

    def test_only_domain_bound_tag_sent_and_blank_verified_before_logo(self):
        self.d.connect.side_effect = [None, OSError('rebooting'), None]
        self.d.firmware_update_state.side_effect = [{'main_page': False}, {'main_page': True}]
        wipe.wipe_storage(self.d, IDENTITY, self.log)
        self.assertEqual(self.d._send_cmd.call_args_list, [call(b'\x20'), call(b'\x21' + TAG)])
        self.assertEqual(self.d.connect.call_count, 3)
        self.assertEqual(self.d.identity, IDENTITY)
        self.assertEqual(self.d.disconnect.call_count, 2)  # first release + still BUSY before reset
        self.assertLess(self.d.method_calls.index(call.get_free()),
                        self.d.method_calls.index(call.push_bytes(wipe.LOGO_DEST, self.logo)))
        self.assertEqual(self.d.pull_bytes.call_args_list,
                         [call('0:/system/wipe.ok', 32), call(wipe.LOGO_DEST, len(self.logo))])
        self.d.rm.assert_not_called()

    def test_clean_state_without_this_wipes_exact_receipt_never_restores_logo(self):
        for receipt in (FileNotFoundError('missing'), bytes(32), NONCE[:-1], NONCE + b'!',
                        ValueError('advertised size exceeds 32')):
            with self.subTest(receipt=receipt):
                self.d._send_cmd.reset_mock()
                self.d._send_cmd.side_effect = [b'\0' + NONCE, b'\0']
                self.d.pull_bytes.side_effect = [receipt]
                with self.assertRaisesRegex(wipe.WipeError, '清空回执'):
                    wipe.wipe_storage(self.d, IDENTITY, self.log)
                self.d.push_bytes.assert_not_called()
                self.d.rm.assert_not_called()
                self.assertEqual(self.d._send_cmd.call_count, 2)

    def test_rejects_no_serial_or_different_handle_before_auth(self):
        for identity in (None, ('port', 2, (1,)), ('serial', '123'), OTHER):
            with self.subTest(identity=identity), self.assertRaises(wipe.WipeError):
                wipe.wipe_storage(self.d, identity, self.log)
        self.d.dev = OTHER
        with self.assertRaises(wipe.WipeError):
            wipe.wipe_storage(self.d, IDENTITY, self.log)
        self.d._send_cmd.assert_not_called()

    def test_preflights_logo_and_key_before_sending_any_commands(self):
        with patch.object(wipe, 'LOGO') as asset:
            for value in (FileNotFoundError(), b'NXN1' + bytes(44)):
                asset.read_bytes.side_effect = [value]
                with self.assertRaisesRegex(wipe.WipeError, 'Logo'):
                    wipe.wipe_storage(self.d, IDENTITY, self.log)
        self.key.side_effect = ValueError('no key')
        with self.assertRaises(ValueError):
            wipe.wipe_storage(self.d, IDENTITY, self.log)
        self.d._send_cmd.assert_not_called()

    def test_bad_challenge_is_not_signed(self):
        for reply in (b'', b'\x01', b'\x02', bytes(32), bytes(34), b'\x01' + NONCE):
            with self.subTest(reply=reply):
                self.d._send_cmd.reset_mock()
                self.d._send_cmd.side_effect = [reply]
                with self.assertRaises(wipe.WipeError):
                    wipe.wipe_storage(self.d, IDENTITY, self.log)
                self.d._send_cmd.assert_called_once_with(b'\x20')
        self.d.connect.assert_not_called()

    def test_rejected_or_unconfirmed_execute_never_replays_or_writes(self):
        for reply, message in ((b'\x01', '拒绝'), (b'\x02', '正忙'), (b'\0\0', '可能已执行'),
                               (OSError('lost ACK'), '可能已执行')):
            with self.subTest(reply=reply):
                self.d._send_cmd.reset_mock()
                self.d._send_cmd.side_effect = [b'\0' + NONCE, reply]
                with self.assertRaisesRegex(wipe.WipeError, message):
                    wipe.wipe_storage(self.d, IDENTITY, self.log)
                self.assertEqual(self.d._send_cmd.call_count, 2)
        self.d.connect.assert_not_called()
        self.d.push_bytes.assert_not_called()

    def test_timeout_or_changed_serial_after_execute_never_writes(self):
        self.d.connect.side_effect = OSError('gone')
        with self.assertRaisesRegex(wipe.WipeError, '超时'):
            wipe.wipe_storage(self.d, IDENTITY, self.log, timeout=2)
        self.d._send_cmd.side_effect = [b'\0' + NONCE, b'\0']
        self.d.connect.side_effect = lambda: setattr(self.d, 'dev', OTHER)
        with self.assertRaisesRegex(wipe.WipeError, '序列号'):
            wipe.wipe_storage(self.d, IDENTITY, self.log)
        self.d.firmware_update_state.assert_not_called()
        self.d.push_bytes.assert_not_called()

    def test_leftovers_or_missing_dir_reject_before_logo(self):
        for target, entries in (('0:/download/', blank_layout('0:/download/') + [('FILE', 'old.nam')]),
                                ('0:/download/bin/', [('FILE', 'stale.bin')]),
                                ('0:/system/', []), ('0:/update/', FileNotFoundError('not mounted'))):
            def listing(path):
                if path != target:
                    return blank_layout(path)
                if isinstance(entries, Exception):
                    raise entries
                return entries
            self.d.list_dir.side_effect = listing
            self.d._send_cmd.side_effect = [b'\0' + NONCE, b'\0']
            with self.subTest(target=target), self.assertRaisesRegex(wipe.WipeError, '未通过校验'):
                wipe.wipe_storage(self.d, IDENTITY, self.log)
        self.d.push_bytes.assert_not_called()

    def test_checks_image_ledger_and_formatted_capacity(self):
        checks = (
            (self.d.image_info, dict(flags=2, seq=0, current=0xff)),
            (self.d.image_info, dict(flags=0, seq=3, current=2)),
            (self.d.get_burn_quota, dict(fault=True, enabled=False, remaining=0)),
            (self.d.get_free, dict(total_kb=16, free_kb=16)),
            (self.d.get_free, dict(total_kb=16200, free_kb=10000)),
            (self.d.get_free, dict(total_kb=16200, free_kb=16300)),
        )
        for method, value in checks:
            with self.subTest(value=value), patch.dict(method.return_value, value, clear=True), \
                    self.assertRaisesRegex(wipe.WipeError, '未通过校验'):
                self.d._send_cmd.side_effect = [b'\0' + NONCE, b'\0']
                wipe.wipe_storage(self.d, IDENTITY, self.log)
        self.d.push_bytes.assert_not_called()

    def test_reports_failed_logo_as_partial_not_another_wipe(self):
        for failed in ('short write', 'bad readback', 'read error'):
            with self.subTest(failed=failed), self.assertRaisesRegex(wipe.WipeError, '已清空并校验，但'):
                self.d._send_cmd.reset_mock()
                self.d._send_cmd.side_effect = [b'\0' + NONCE, b'\0']
                self.d.push_bytes.return_value = 0 if failed == 'short write' else len(self.logo)
                self.d.pull_bytes.side_effect = [NONCE, OSError('gone') if failed == 'read error' else b'bad']
                wipe.wipe_storage(self.d, IDENTITY, self.log)
            self.assertEqual(self.d._send_cmd.call_count, 2)


class WipeMenuTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import full_writer
        from PyQt5.QtWidgets import QApplication
        cls.writer = full_writer
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        device = Mock(identity=IDENTITY)
        device.is_connected.return_value = False
        with patch('daplink_manager.DAPLinkDevice', return_value=device):
            self.w = self.writer.FullWriter()
        self.addCleanup(self.w.deleteLater)
        self.addCleanup(self.w.close)
        self.assertFalse(self.w.wipe_action.isEnabled())
        device.is_connected.return_value = True
        self.w._update_toolbar_state()

    def test_only_full_menu_and_cancel_is_default(self):
        from customer_writer import CustomerWriter
        from PyQt5.QtWidgets import QMessageBox
        customer = CustomerWriter(device_factory=Mock())
        self.addCleanup(customer.close)
        self.assertNotIn('清空烧录器存储', [a.text() for a in customer.menuBar().actions()])
        self.assertIn(self.w.wipe_action, self.w.menuBar().actions())
        self.assertEqual([a.text() for a in self.w.toolbar.actions() if not a.isSeparator()],
                         ['U盘', '主界面', '打开Flash文件', 'OPT 配置', '上传升级文件'])
        with patch.object(QMessageBox, 'warning', return_value=QMessageBox.No) as confirm, \
                patch.object(wipe, 'wipe_storage') as execute:
            self.w.wipe_action.trigger()
            self.assertEqual(confirm.call_args.args[-1], QMessageBox.No)
            self.assertIn(IDENTITY[1].upper(), confirm.call_args.args[2])
            execute.assert_not_called()

    def test_connection_changed_while_confirming_never_starts(self):
        from PyQt5.QtWidgets import QMessageBox
        def change(*_):
            self.w.device.identity = OTHER
            return QMessageBox.Yes
        with patch.object(QMessageBox, 'warning', side_effect=change) as dialog, \
                patch.object(self.w, '_start_worker') as start:
            self.w.wipe_action.trigger()
            self.assertEqual(dialog.call_count, 2)
            start.assert_not_called()

    def test_confirmed_worker_reserves_usb_until_it_finishes(self):
        from PyQt5.QtTest import QTest
        from PyQt5.QtWidgets import QMessageBox
        entered, release = threading.Event(), threading.Event()
        def working(device, identity, log):
            self.assertIs(device, self.w.device)
            self.assertEqual(identity, IDENTITY)
            log('正在校验…')
            entered.set()
            self.assertTrue(release.wait(3))
        with patch.object(QMessageBox, 'warning', return_value=QMessageBox.Yes) as warning, \
                patch.object(QMessageBox, 'information') as success, \
                patch.object(wipe, 'wipe_storage', side_effect=working) as execute:
            self.w.wipe_action.trigger()
            try:
                self.assertTrue(entered.wait(3))
                self.assertFalse(self.w.wipe_action.isEnabled())
                self.assertFalse(self.w.btn_disk.isEnabled())
                self.assertFalse(self.w._can_use_usb())
                self.w._poll_connection()
                self.w._on_wipe_storage()
                self.assertIsNone(self.w._connection_job)
            finally:
                release.set()
                deadline = time.monotonic() + 3
                while self.w._usb_busy and time.monotonic() < deadline:
                    QTest.qWait(10)
            execute.assert_called_once()
            warning.assert_called_once()
            success.assert_called_once()
            self.assertTrue(self.w.wipe_action.isEnabled())


if __name__ == '__main__':
    unittest.main()
