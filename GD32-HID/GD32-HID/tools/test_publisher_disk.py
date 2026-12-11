"""Publisher disk tests: no real keys, USB, volumes, Explorer, or network."""
from contextlib import nullcontext
from dataclasses import replace
import os
from pathlib import PureWindowsPath
import struct
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import daplink_manager as host
import publisher_disk as disk
from firmware_upgrade import DiskTarget
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QMessageBox
from probe_device import ProgrammerNotFound
from windows_release import release_policy


SERIAL = "AABBCCDDEEFF"
TARGET = DiskTarget(PureWindowsPath("R:/"),
                    PureWindowsPath("//?/Volume{11111111-2222-3333-4444-555555555555}/"), serial=SERIAL)
CHALLENGE = b"\x00" + bytes(range(32, 64))
PROOF = bytes.fromhex("ee25143842c1df43154c98d29ccd4ad23fde5f8ce228a2510531f9b3a26ade41")


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.device = Mock(identity=("serial", SERIAL.lower()), _command_lock=threading.RLock())
        self.device.is_connected.return_value = True
        self.device._send_cmd.side_effect = [CHALLENGE, b"\0"]
        self.enterContext(patch.object(disk, "os", Mock()))
        disk.os.name = "nt"
        self.key = self.enterContext(patch.object(disk, "load_sealing_key", return_value=bytes(range(32))))
        self.scan = self.enterContext(patch.object(disk, "_matching_disk", return_value=None))
        self.explore = self.enterContext(patch.object(disk, "_explore"))
        self.enterContext(patch.object(disk, "time"))
        disk.time.monotonic.side_effect = iter(range(100))

    def test_waits_for_serial_and_sends_only_tag(self):
        self.scan.side_effect = [None, None, TARGET]
        self.assertIs(disk.open_disk(self.device), TARGET)
        self.assertEqual(self.device._send_cmd.call_args_list, [call(b"\x1e"), call(b"\x1f" + PROOF)])
        self.assertEqual(self.scan.call_args_list, [call(SERIAL)] * 3)
        self.device.disconnect.assert_called_once()
        self.assertEqual(self.device.identity, ("serial", SERIAL.lower()))
        self.explore.assert_called_once_with(TARGET)

    def test_factory_build_without_disk_is_reported_without_open(self):
        self.device._send_cmd.side_effect = [b"\x01\x01"]
        with self.assertRaisesRegex(disk.DiskError, "出厂版 Bootloader 不提供U盘"):
            disk.open_disk(self.device)
        self.device._send_cmd.assert_called_once_with(disk.CHALLENGE)
        self.device.disconnect.assert_not_called()
        self.explore.assert_not_called()

    def test_refuses_busy_unsupported_short_overlong_or_lost_ack(self):
        for stage in (0, 1):
            for bad in (b"", b"\x01", b"\x02", bytes(2), bytes(32), bytes(34), OSError("lost ACK")):
                with self.subTest(stage=stage, bad=bad):
                    self.device._send_cmd.reset_mock()
                    self.device._send_cmd.side_effect = [CHALLENGE, bad] if stage else [bad]
                    with self.assertRaises((disk.DiskError, OSError)):
                        disk.open_disk(self.device)
                    self.assertEqual(self.device._send_cmd.call_count, 1 + stage)
                    self.explore.assert_not_called()

    def test_refuses_missing_identity_existing_disk_missing_key_and_timeout(self):
        self.device.identity = ("port", 1, (2,))
        with self.assertRaisesRegex(disk.DiskError, "序列号"):
            disk.open_disk(self.device)
        self.device.identity = ("serial", SERIAL)
        self.scan.return_value = TARGET
        with self.assertRaisesRegex(disk.DiskError, "已存在"):
            disk.open_disk(self.device)
        self.scan.return_value = None
        self.key.side_effect = ValueError("missing key")
        with self.assertRaises(ValueError):
            disk.open_disk(self.device)
        self.device._send_cmd.assert_not_called()
        self.key.side_effect = None
        with self.assertRaisesRegex(disk.DiskError, "超时"):
            disk.open_disk(self.device, timeout=2)
        self.assertEqual(self.device._send_cmd.call_count, 2)
        self.explore.assert_not_called()


class StorageTests(unittest.TestCase):
    def test_identity_uses_suitable_inquiry_and_serial_or_pnp_disk_number(self):
        physical = Mock(return_value=struct.pack("<III", 7, 42, 1))
        with patch.object(disk, "_windows_descriptor") as desc, patch.object(disk, "_usb_disk_numbers") as pnp:
            for identity, result in ((None, False), (((), SERIAL), True), (((), "123456789ABC"), False)):
                desc.return_value = identity
                self.assertEqual(disk._same_device(physical, SERIAL), result)
            pnp.assert_not_called()
            desc.return_value = ((), None)
            for numbers, result in ((set(), False), ({99}, False), ({99, 42}, False), ({42}, True)):
                pnp.return_value = numbers
                self.assertEqual(disk._same_device(physical, SERIAL), result)
                pnp.assert_called_with(SERIAL)

    def test_selection_never_guesses_unidentified_volume_or_duplicate_match(self):
        unknown = replace(TARGET, serial=None)
        wrong = replace(TARGET, serial="123456789ABC")
        with patch.object(disk, "programmer_volumes", return_value=[unknown, wrong]) as mounted, \
                patch.object(disk, "_windows_volume", side_effect=lambda *a: nullcontext(Mock())), \
                patch.object(disk, "_same_device", return_value=False) as checked:
            self.assertIsNone(disk._matching_disk(SERIAL))
            checked.return_value = True
            self.assertEqual(disk._matching_disk(SERIAL), TARGET)
            mounted.return_value = [TARGET, unknown]
            with self.assertRaisesRegex(disk.DiskError, "多个"):
                disk._matching_disk(SERIAL)

    def test_explorer_only_receives_verified_volume_guid(self):
        with patch.object(disk, "_windows_volume", return_value=nullcontext(Mock())), \
                patch.object(disk, "_same_device", return_value=False) as checked, \
                patch.object(disk.os, "startfile", create=True) as launch:
            with self.assertRaises(disk.DiskError):
                disk._explore(TARGET)
            checked.return_value = True
            for bad in ("R:\\", r"R:\ & not-a-command", r"\\server\share"):
                with self.assertRaises(disk.DiskError):
                    disk._explore(replace(TARGET, path=PureWindowsPath(bad)))
            launch.assert_not_called()
            disk._explore(TARGET)
            launch.assert_called_once_with(str(TARGET.path).rstrip("\\") + "\\", "explore")

    def test_eject_revalidates_the_open_handle_and_does_not_force_a_busy_volume(self):
        control = Mock()
        with patch.object(disk, "_matching_disk", return_value=replace(TARGET, path="other")) as scan, \
                patch.object(disk, "_windows_volume", return_value=nullcontext(control)) as handle, \
                patch.object(disk, "_same_device", return_value=False) as same:
            with self.assertRaises(disk.DiskGone):
                disk.eject_disk(TARGET)
            handle.assert_not_called()
            scan.return_value = TARGET
            with self.assertRaises(disk.DiskError):
                disk.eject_disk(TARGET)
            control.assert_not_called()
            same.return_value = True
            control.side_effect = OSError("in use")
            with self.assertRaisesRegex(disk.DiskError, "安全弹出"):
                disk.eject_disk(TARGET)
            self.assertEqual(control.call_args_list, [call(0x00090018)])
            control.reset_mock(side_effect=True)
            disk.eject_disk(TARGET)
            self.assertEqual(control.call_args_list, [call(0x00090018), call(0x00090020),
                                                      call(0x002D4804, b"\0"), call(0x002D4808)])


class ToolbarTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def until(self, condition):
        deadline = time.monotonic() + 3
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(condition())

    def settle(self, window):
        self.until(lambda: not window._usb_busy)

    def poll_n_times(self, window, count):
        for _ in range(count):
            window._poll_connection()
            self.until(lambda: window._connection_job is None)

    def test_button_worker_interlocks_eject_and_customer_exclusion(self):
        from customer_writer import CustomerWriter
        customer = CustomerWriter(device_factory=Mock())
        self.addCleanup(customer.close)
        self.assertFalse(hasattr(customer, "btn_disk"))
        with self.assertRaises(ValueError):
            release_policy.check_names(["nested/publisher_disk.pyc"], "customer")
        self.assertIn("publisher_disk", release_policy.REQUIRED["full"])
        device = Mock(identity=("serial", SERIAL))
        device.is_connected.return_value = False
        window = host.DAPLinkManager(device=device)
        self.addCleanup(window.close)
        self.assertIn(window.btn_disk, window.toolbar.actions())
        self.assertFalse(window.btn_disk.isEnabled())
        device.is_connected.return_value = True
        window._connection_job = object()
        window._update_toolbar_state()
        self.assertFalse(window.btn_disk.isEnabled())
        window._connection_job = None
        window._update_toolbar_state()
        entered, release = threading.Event(), threading.Event()

        def opening(device):
            self.assertIs(device, window.device)
            entered.set()
            self.assertTrue(release.wait(3))
            device.is_connected.return_value = False
            return TARGET

        with patch.object(disk, "open_disk", side_effect=opening) as op, patch.object(disk, "eject_disk") as eject:
            window.btn_disk.trigger()
            self.assertTrue(entered.wait(3))
            try:
                self.assertFalse(window.btn_disk.isEnabled())
                self.assertFalse(window._can_use_usb())
                window._poll_connection()
                window._on_disk()
                self.assertIsNone(window._connection_job)
            finally:
                release.set()
                self.settle(window)
            op.assert_called_once()
            self.assertEqual(window.btn_disk.text(), "弹出U盘")
            self.assertTrue(window.btn_disk.isEnabled())
            window._poll_connection()
            self.assertIsNone(window._connection_job)
            device.connect.assert_not_called()
            self.assertFalse(window.btn_remote_image.isEnabled())
            window.btn_disk.trigger()
            self.settle(window)
            eject.assert_called_once_with(TARGET)
            self.assertEqual(window.btn_disk.text(), "U盘")
            self.assertFalse(window.btn_disk.isEnabled())

        window._startup_connection_timer.stop()
        window._connection_timer.stop()
        device.connect.side_effect = ProgrammerNotFound("Original programmer not present")
        self.poll_n_times(window, 3)
        self.assertEqual(device.connect.call_args_list, [call()] * 3)
        self.assertEqual(device.identity, ("serial", SERIAL))
        self.assertEqual(window.lbl_status_text.text(), "等待原烧录器重新连接…")

    def test_uncertain_disk_authorization_keeps_the_original_pin(self):
        device = Mock(identity=("serial", SERIAL))
        device.is_connected.return_value = True
        window = host.DAPLinkManager(device=device)
        self.addCleanup(window.close)
        window._startup_connection_timer.stop()
        window._connection_timer.stop()

        def lost_reply(_device):
            device.is_connected.return_value = False
            raise OSError("lost OPEN acknowledgement")

        with patch.object(disk, "open_disk", side_effect=lost_reply), patch.object(QMessageBox, "warning") as warn:
            window.btn_disk.trigger()
            self.settle(window)
        warn.assert_called_once()
        self.assertEqual(window.lbl_status_text.text(), "等待原烧录器重新连接…")
        device.connect.side_effect = ProgrammerNotFound("Original programmer not present")
        self.poll_n_times(window, 2)
        self.assertEqual(device.connect.call_args_list, [call(), call()])
        self.assertEqual(device.identity, ("serial", SERIAL))

        def original_returns():
            device.is_connected.return_value = True

        device.connect.side_effect = original_returns
        self.poll_n_times(window, 1)
        self.assertTrue(window._can_use_usb())
        self.assertFalse(window._maintenance_pin)

    def test_close_waits_for_safe_eject_without_restarting_discovery(self):
        device = Mock(identity=("serial", SERIAL))
        device.is_connected.return_value = True
        window = host.DAPLinkManager(device=device)
        self.addCleanup(window.close)
        window.show()
        entered, release = threading.Event(), threading.Event()

        def open_device(_device):
            device.is_connected.return_value = False
            return TARGET

        def eject_device(_disk):
            entered.set()
            self.assertTrue(release.wait(3))

        with patch.object(disk, "open_disk", side_effect=open_device), \
                patch.object(disk, "eject_disk", side_effect=eject_device) as eject:
            window.btn_disk.trigger()
            self.settle(window)
            self.assertEqual(window.btn_disk.text(), "弹出U盘")
            self.assertFalse(window.close())  # Close is only accepted after safe eject.
            try:
                self.assertTrue(entered.wait(3))
                self.assertTrue(window.isVisible())
                window._poll_connection()
                device.connect.assert_not_called()
                device.disconnect.assert_not_called()
            finally:
                release.set()
                self.settle(window)
            eject.assert_called_once_with(TARGET)
        self.assertFalse(window.isVisible())
        QTest.qWait(30)
        device.connect.assert_not_called()
        device.disconnect.assert_called_once()
        self.assertFalse(window._connection_timer.isActive())


if __name__ == "__main__":
    unittest.main()
