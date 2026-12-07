"""Programmer firmware upgrade: sealing, image service endpoints, customer flow and USB commands."""
import base64
from contextlib import contextmanager
import os
import struct
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import mock_open, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from firmware_package import (APP_LIMIT, DEVICE_HINT, FIRMWARE_ROLE, FIRMWARE_SLOT, burn_code,
                              check_app_binary, check_package)
from firmware_upgrade import (BOOT_SEALED_BCD, OLD_BOOT_TEXT, OLD_SERVER_TEXT, RESULT_LIMIT, AppTarget,
                              DiskTarget, UpgradeError, find_target, parse_result, upgrade_firmware, wait_result)
from image_reader import ImageReader, RemoteImageRejected
from probe_device import (CMD_CLOSE_FILE, CMD_FW_UPDATE_BEGIN, CMD_FW_UPDATE_COMMIT, CMD_WRITE_DATA,
                          DAPLinkDevice, FW_REJECT_NOT_MAIN, FirmwareUpdateRejected,
                          FirmwareUpdateUnsupported, MAX_DATA)
from publisher_seal import _seal_asset, seal_firmware
from remote_image_client import RemoteImageClient
from remote_image_server import create_server
from sealed_image import SEALED_HEADER
from test_remote_image_server import running


KEY = bytes(range(32))
APP = struct.pack("<II", 0x2000A000, 0x0800C000 + 0x1F1) + bytes((n * 13 + 5) % 256 for n in range(3000))
CHECKSUM = sum(APP) & 0xFFFFFFFF
SERIAL = "123456789ABC"


class PackageTests(unittest.TestCase):
    def test_application_check_rejects_other_binaries(self):
        self.assertEqual(check_app_binary(APP), CHECKSUM)
        bootloader = struct.pack("<II", 0x20003000, 0x08000101) + bytes(64)
        target = struct.pack("<II", 0x20001000, 0x08000201) + bytes(64)
        for data, text in ((bootloader, "复位向量"), (target, "复位向量"), (APP[:7], "大小"),
                           (APP + bytes(APP_LIMIT), "大小"),
                           (struct.pack("<II", 0x2000A004, 0x0800C1F1) + APP[8:], "栈指针"),
                           (struct.pack("<II", 0x2000A000, 0x0800C1F0) + APP[8:], "复位向量")):
            with self.subTest(text=text, size=len(data)), self.assertRaisesRegex(ValueError, text):
                check_app_binary(data)

    def test_sealed_firmware_uses_its_own_slot_and_role(self):
        revision = uuid.UUID(int=7)
        package, summary = seal_firmware(APP, "D:/build/DAPlink.bin", KEY, revision)
        self.assertEqual(summary["name"], "DAPlink.bin")
        self.assertEqual(summary["checksum"], CHECKSUM)
        self.assertEqual(SEALED_HEADER.unpack_from(package),
                         (b"NXS4", revision.bytes, FIRMWARE_SLOT, FIRMWARE_ROLE, len(APP)))
        self.assertEqual(package, _seal_asset(APP, KEY, revision.bytes, FIRMWARE_SLOT, FIRMWARE_ROLE))
        self.assertNotIn(APP[8:64], package)
        self.assertEqual(check_package(package, summary), package)
        image_asset = _seal_asset(APP, KEY, revision.bytes, 3, 1)
        with self.assertRaisesRegex(ValueError, "长度|密文头"):
            check_package(image_asset, summary)
        with self.assertRaisesRegex(ValueError, "摘要"):
            check_package(package[:-1] + bytes([package[-1] ^ 1]), summary)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.key = "publisher-only-key"
        self.server = create_server("127.0.0.1", 0, Path(directory) / "images.sqlite3", self.key)
        self.url = self.enterContext(running(self.server))
        self.publisher = RemoteImageClient(self.url, self.key, sealing_key=KEY)
        self.reader = ImageReader(self.url)

    def test_publish_then_download_by_code_only(self):
        info = self.publisher.publish_firmware(APP, "DAPlink.bin", "fw-code-1")
        self.assertEqual((info["checksum"], info["size"], info["downloads"]), (CHECKSUM, len(APP), 0))
        package, received = self.reader.download_firmware("fw-code-1")
        self.assertEqual(received["checksum"], CHECKSUM)
        self.assertEqual(received["downloads"], 1)
        self.assertEqual(package, _seal_asset(APP, KEY, bytes.fromhex(received["revision"]),
                                              FIRMWARE_SLOT, FIRMWARE_ROLE))
        self.assertEqual(self.reader.download_firmware("fw-code-1")[1]["downloads"], 2)
        with self.assertRaises(RemoteImageRejected) as caught:
            self.reader.download_firmware("fw-code-2")
        self.assertEqual(caught.exception.status, 404)

    def test_codes_keep_separate_firmware_and_reupload_overwrites(self):
        other = APP[:8] + bytes(reversed(APP[8:]))
        self.publisher.publish_firmware(APP, "a.bin", "code-a")
        self.publisher.publish_firmware(other, "b.bin", "code-b")
        self.reader.download_firmware("code-a")
        self.assertEqual(self.reader.download_firmware("code-b")[1]["name"], "b.bin")
        self.publisher.publish_firmware(other, "a2.bin", "code-a")
        package, info = self.reader.download_firmware("code-a")
        self.assertEqual((info["name"], info["checksum"], info["downloads"]),
                         ("a2.bin", sum(other) & 0xFFFFFFFF, 1))
        page = self.request("GET", "/")[1].decode()
        for text in ("a2.bin", "b.bin", burn_code(sum(other) & 0xFFFFFFFF)):
            self.assertIn(text, page)
        for secret in ("code-a", "code-b", self.key, base64.b64encode(package[:48]).decode()):
            self.assertNotIn(secret, page)

    def request(self, method, path, body=None, headers=None):
        import http.client
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def test_publish_requires_key_and_rejects_bad_packages(self):
        with self.assertRaisesRegex(RemoteImageRejected, "发布密钥"):
            RemoteImageClient(self.url, "wrong", sealing_key=KEY).publish_firmware(APP, "a.bin", "c")
        with self.assertRaisesRegex(RemoteImageRejected, "提取码和发布密钥必须不同"):
            self.publisher.publish_firmware(APP, "a.bin", self.key)
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            RemoteImageClient("http://192.0.2.1:8765", self.key, sealing_key=KEY).publish_firmware(
                APP, "a.bin", "c")
        package, summary = seal_firmware(APP, "a.bin", KEY, uuid.uuid4())
        tampered = package[:-1] + bytes([package[-1] ^ 1])
        import json
        body = json.dumps({"code": "c", "summary": summary,
                           "package": base64.b64encode(tampered).decode()}).encode()
        status, reply = self.request("POST", "/v5/firmware-publish", body,
                                     {"Content-Type": "application/json", "Authorization": "Bearer " + self.key})
        self.assertEqual(status, 400)
        self.assertIn("摘要", json.loads(reply)["error"])
        status, _ = self.request("POST", "/v5/firmware-download", json.dumps({"code": "c", "x": 1}).encode(),
                                 {"Content-Type": "application/json"})
        self.assertEqual(status, 400)


class FakeDevice:
    def __init__(self, state=None, present=True, unsupported=False, result=None, reject=None, serial=None):
        self.state = state or dict(main_page=True, bootloader=True, key=True)
        self.present, self.unsupported, self.result, self.reject = present, unsupported, result, reject
        self.serial, self.identity = serial, None
        self.pushed = None
        self.closed = 0

    def connect(self):
        identity = ("serial", self.serial) if self.serial else None
        if not self.present or (self.identity is not None and self.identity != identity):
            raise ConnectionError("未找到烧录器")
        self.identity = identity

    def disconnect(self):
        self.closed += 1

    def firmware_update_state(self):
        if self.unsupported:
            raise FirmwareUpdateUnsupported("old")
        return self.state

    def push_firmware_update(self, package, callback=None):
        if self.reject:
            raise FirmwareUpdateRejected(self.reject)
        self.pushed = package

    def pull_bytes(self, path, maximum):
        assert path == "/update/result.txt"
        assert maximum == RESULT_LIMIT
        if self.result is None:
            raise RuntimeError("missing")
        return self.result


class Factory:
    def __init__(self, *devices):
        self.devices = list(devices)

    def __call__(self):
        return self.devices.pop(0) if self.devices else FakeDevice(present=False)


class FakeReader:
    def __init__(self, error=None):
        self.package, self.info = seal_firmware(APP, "DAPlink.bin", KEY, uuid.UUID(int=9))
        self.info = dict(self.info, published_at="2026-12-04T10:00:00+00:00", downloads=1)
        self.error = error
        self.calls = 0

    def download_firmware(self, code):
        self.calls += 1
        if self.error:
            raise self.error
        return self.package, self.info


def ok(checksum=CHECKSUM):
    return f"NXBL-SEALED-UPD1 OK {checksum:08X}\r\n".encode()


class FlowTests(unittest.TestCase):
    def run_flow(self, factory, reader=None, volumes=(), versions=None, eject=True):
        lines = []
        reader = reader or FakeReader()
        result = upgrade_firmware(reader, "code", factory, lines.append,
                                  volumes=volumes if callable(volumes) else lambda: list(volumes),
                                  boot_versions=lambda: versions, eject=eject if callable(eject) else lambda root: eject,
                                  sleep=lambda seconds: None, clock=iter(range(10_000)).__next__)
        return result, lines, reader

    def assert_hint(self, factory, reader=None, **kwargs):
        reader = reader or FakeReader()
        with self.assertRaises(UpgradeError) as caught:
            self.run_flow(factory, reader, **kwargs)
        self.assertIn(DEVICE_HINT, str(caught.exception))
        return reader

    def test_main_page_upload_waits_for_the_bootloader_result(self):
        app = FakeDevice(serial=SERIAL)
        devices = Factory(app, FakeDevice(present=False), FakeDevice(serial="000000000000", result=ok(0)),
                          FakeDevice(serial=SERIAL, result=ok()))
        result, lines, reader = self.run_flow(devices, volumes=lambda: self.fail("unexpected disk scan"))
        self.assertEqual(result, CHECKSUM)
        self.assertEqual(app.pushed, reader.package)
        self.assertTrue(app.closed)
        self.assertIn(f"升级成功，烧录码 {CHECKSUM:08X}。", lines)
        self.assertTrue(any("请勿断电" in line for line in lines))

    def test_programmer_away_from_main_page_or_missing_gets_the_hint_before_download(self):
        reader = self.assert_hint(Factory(FakeDevice(state=dict(main_page=False, bootloader=True, key=True))))
        self.assertEqual(reader.calls, 0)
        self.assertEqual(self.assert_hint(Factory()).calls, 0)
        self.assertEqual(self.assert_hint(Factory(FakeDevice(unsupported=True))).calls, 0)
        reader = self.assert_hint(Factory(FakeDevice(reject=FW_REJECT_NOT_MAIN)))
        self.assertEqual(reader.calls, 1)

    def test_old_bootloader_and_old_server_are_named(self):
        state = dict(main_page=True, bootloader=False, key=True)
        with self.assertRaisesRegex(UpgradeError, OLD_BOOT_TEXT):
            self.run_flow(Factory(FakeDevice(state=state)))
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(UpgradeError, OLD_BOOT_TEXT):
                self.run_flow(Factory(), volumes=[Path(folder)], versions=[0x0100])
        old_server = RemoteImageRejected(404, "未知的镜像服务接口")
        with self.assertRaisesRegex(UpgradeError, OLD_SERVER_TEXT):
            self.run_flow(Factory(FakeDevice()), FakeReader(old_server))

    def test_usb_disk_mode_writes_the_package_and_reads_the_result(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "update").mkdir()
            (root / "update" / "result.txt").write_bytes(ok(0))
            disk = DiskTarget(root, root, serial=SERIAL)
            factory = Factory(FakeDevice(present=False), FakeDevice(present=False), FakeDevice(serial=SERIAL, result=ok()))
            result, lines, reader = self.run_flow(factory, volumes=[disk], versions=[BOOT_SEALED_BCD])
            self.assertEqual(result, CHECKSUM)
            self.assertEqual((root / "update" / "DAPlink.nxu").read_bytes(), reader.package)
            self.assertFalse((root / "update" / "result.txt").exists())
            self.assertFalse((root / "update" / "DAPlink.nxt").exists())
            self.assertTrue(any("已弹出U盘" in line for line in lines))
            factory = Factory(FakeDevice(present=False), FakeDevice(serial=SERIAL, result=ok()))
            _, lines, _ = self.run_flow(factory, volumes=[disk], versions=None, eject=False)
            self.assertTrue(any("复位键" in line for line in lines))

    def test_bootloader_only_returns_fresh_error_on_its_pinned_volume(self):
        with tempfile.TemporaryDirectory() as folder:
            guid = Path(folder)
            original = DiskTarget(guid / "old-letter", guid, serial=SERIAL)
            returned = DiskTarget(guid / "new-letter", guid, serial=SERIAL)
            (guid / "update").mkdir()
            receipt = guid / "update" / "result.txt"
            receipt.write_bytes(ok())  # Even an old receipt for this exact package must not succeed.

            def scans():
                yield [original]  # selection
                yield [original]  # install
                self.assertFalse(receipt.exists())
                yield []
                yield [returned]  # report not readable yet
                receipt.write_bytes(b"NXBL-SEALED-UPD1 ERR 2\r\n")
                yield [returned]

            with self.assertRaisesRegex(UpgradeError, "RDP.*密钥.*ERR 2.*联系供应商"):
                self.run_flow(Factory(), volumes=scans().__next__)

    def test_disk_ok_still_requires_the_expected_checksum(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for checksum in (CHECKSUM, CHECKSUM ^ 1):
                def eject(path):
                    (path / "update" / "result.txt").write_bytes(ok(checksum))
                    return True

                with self.subTest(checksum=checksum):
                    disk = DiskTarget(root, root)
                    if checksum == CHECKSUM:
                        self.assertEqual(self.run_flow(Factory(), volumes=[disk], eject=eject)[0], checksum)
                    else:
                        with self.assertRaisesRegex(UpgradeError, "不一致"):
                            self.run_flow(Factory(), volumes=[disk], eject=eject)

    def test_absent_swapped_or_ambiguous_disks_are_never_opened(self):
        root = Path("unused")
        disk = DiskTarget(root, root, serial=SERIAL)
        swapped = DiskTarget(root, root, serial="000000000000")
        serialless_mount = DiskTarget(root, root, devnum=42)
        for original, scan in ((disk, []), (disk, [root]), (disk, [swapped]),
                               (disk, [DiskTarget(root, root / "other-guid", serial=SERIAL)]),
                               (disk, [disk, swapped]), (serialless_mount, [serialless_mount])):
            with self.subTest(scan=scan), patch("firmware_upgrade._pinned_mount") as pin:
                other_app = FakeDevice(serial=swapped.serial, result=ok())
                with self.assertRaisesRegex(UpgradeError, "超时"):
                    wait_result(Factory(other_app), 3, disk=original, volumes=lambda: scan,
                                sleep=lambda _: None, clock=iter(range(10)).__next__)
                pin.assert_not_called()

    def test_linux_remount_reads_through_the_new_pin(self):
        original = DiskTarget(Path("old"), Path("old"), devnum=1, serial=SERIAL)
        returned = DiskTarget(Path("new"), Path("new"), devnum=2, serial=SERIAL)
        with tempfile.TemporaryDirectory() as folder:
            pinned = Path(folder)
            (pinned / "update").mkdir()
            (pinned / "update" / "result.txt").write_bytes(ok())
            attempts = []

            @contextmanager
            def pin(disk):
                attempts.append(disk)
                if len(attempts) == 1:
                    raise UpgradeError("mount changed during open")
                yield pinned

            with patch("firmware_upgrade._pinned_mount", pin):
                result = wait_result(Factory(), 4, disk=original, volumes=lambda: [returned],
                                     sleep=lambda _: None, clock=iter(range(10)).__next__)
            self.assertEqual(result, CHECKSUM)
            self.assertEqual(attempts, [returned, returned])

    def test_disk_receipt_is_bounded_and_rejects_a_valid_prefix(self):
        disk = DiskTarget(Path("unused"), Path("unused"), serial=SERIAL)
        payload = ok().ljust(RESULT_LIMIT, b" ") + b"X" * 4096
        with patch.object(Path, "open", mock_open(read_data=payload)) as opened:
            with self.assertRaisesRegex(UpgradeError, "过大"):
                wait_result(Factory(), 3, disk=disk, volumes=lambda: [disk],
                            sleep=lambda _: None, clock=iter(range(10)).__next__)
            opened().read.assert_called_once_with(RESULT_LIMIT + 1)

    def test_app_reports_specific_factory_faults(self):
        for code, text in ((2, "RDP.*密钥"), (6, "未开启读保护"), (7, "OBERR"), (8, "密钥记录无效")):
            report = f"NXBL-SEALED-UPD1 ERR {code}\r\n".encode()
            with self.subTest(code=code), self.assertRaisesRegex(UpgradeError, text + ".*联系供应商"):
                self.run_flow(Factory(FakeDevice(serial=SERIAL), FakeDevice(serial=SERIAL, result=report)))

    def test_volume_changed_during_download_never_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            scans = iter([[DiskTarget(root, root, serial='AAAA')], [DiskTarget(root, root, serial='BBBB')]])
            with self.assertRaisesRegex(UpgradeError, '更换'):
                upgrade_firmware(FakeReader(), 'code', Factory(), lambda line: None,
                                 volumes=lambda: next(scans), boot_versions=lambda: None)
            self.assertFalse((root / 'update').exists())

    def test_windows_storage_reply_is_checked_on_the_selected_volume(self):
        from firmware_upgrade import _windows_descriptor
        fields = (b'NXWRITER', b'NXBL-SEALED-UPD1', b'2.00', b'123456789ABC')
        reply = bytearray(36)
        for i, field in enumerate(fields):
            struct.pack_into('<I', reply, 12 + 4*i, len(reply))
            reply.extend(field + b'\0')
        struct.pack_into('<I', reply, 4, len(reply))
        struct.pack_into('<I', reply, 28, 7)
        self.assertEqual(_windows_descriptor(bytes(reply)), (fields[:3], '123456789ABC'))
        self.assertIsNone(_windows_descriptor(bytes(reply).replace(b'NXWRITER', b'ORDINARY')))
        self.assertIsNone(_windows_descriptor(bytes(reply[:36])))

    def test_several_disks_or_undecodable_results_stop(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            with self.assertRaisesRegex(UpgradeError, "多个"):
                find_target(Factory(), lambda: [Path(first), Path(second)], lambda: None)
        self.assertIsInstance(find_target(Factory(FakeDevice()), lambda: [], lambda: None), AppTarget)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'download').mkdir()
            (root / 'system').mkdir()
            reader = self.assert_hint(Factory(), volumes=[root], versions=[BOOT_SEALED_BCD])
            self.assertEqual(reader.calls, 0)
            self.assertFalse((root / 'update').exists())
        with self.assertRaisesRegex(UpgradeError, "认证失败"):
            parse_result(b"NXBL-SEALED-UPD1 ERR 3\r\n")
        with self.assertRaisesRegex(UpgradeError, "格式无效"):
            parse_result(b"garbage")
        with self.assertRaisesRegex(UpgradeError, "不一致"):
            self.run_flow(Factory(FakeDevice(), FakeDevice(result=ok(CHECKSUM ^ 1))))
        with self.assertRaisesRegex(UpgradeError, "超时"):
            self.run_flow(Factory(FakeDevice()))


class Endpoint:
    def __init__(self, device, direction):
        self.device, self.direction = device, direction

    def write(self, data, timeout):
        self.device.sent.append(bytes(data))

    def read(self, size, timeout):
        return self.device.replies.pop(0)


class UsbCommandTests(unittest.TestCase):
    def device(self, replies):
        device = DAPLinkDevice()
        device.dev = object()
        device.sent, device.replies = [], list(replies)
        device.ep_out, device.ep_in = Endpoint(device, "out"), Endpoint(device, "in")
        return device

    def test_upload_sends_begin_chunks_and_commit(self):
        package = bytes(range(256)) * 3
        chunks = (len(package) + MAX_DATA - 1) // MAX_DATA
        device = self.device([b"\0"] * (chunks + 2))
        device.push_firmware_update(package)
        self.assertEqual(device.sent[0], bytes([CMD_FW_UPDATE_BEGIN]) + struct.pack("<I", len(package)))
        self.assertEqual(b"".join(item[1:] for item in device.sent[1:-1]), package)
        self.assertTrue(all(item[0] == CMD_WRITE_DATA for item in device.sent[1:-1]))
        self.assertEqual(device.sent[-1], bytes([CMD_FW_UPDATE_COMMIT]))

    def test_rejections_and_aborts(self):
        device = self.device([b"\x01\x01"])
        with self.assertRaises(FirmwareUpdateRejected) as caught:
            device.push_firmware_update(b"x" * 100)
        self.assertEqual(caught.exception.reason, FW_REJECT_NOT_MAIN)
        device = self.device([b"\0", b"\x01", b"\0"])
        with self.assertRaisesRegex(RuntimeError, "偏移 0"):
            device.push_firmware_update(b"x" * 100)
        self.assertEqual(device.sent[-1], bytes([CMD_CLOSE_FILE]))
        self.assertEqual(self.device([b"\0\x07"]).firmware_update_state(),
                         dict(main_page=True, bootloader=True, key=True))
        self.assertFalse(self.device([b"\x02"]).firmware_update_state()["main_page"])
        with self.assertRaises(FirmwareUpdateUnsupported):
            self.device([b"\x01"]).firmware_update_state()


def offline_upgrade(reader, code, device_factory, log, **kwargs):
    """The real flow without the host's removable disks, USB listing or poll delay."""
    return upgrade_firmware(reader, code, device_factory, log, progress=kwargs.get("progress"),
                            volumes=lambda: [], boot_versions=lambda: None, sleep=lambda seconds: None)


class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from desktop_qt import _fix_qt_plugin_path
        _fix_qt_plugin_path()
        from PyQt5.QtWidgets import QApplication
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.folder = Path(directory)
        self.key = "publisher-only-key"
        self.url = self.enterContext(running(create_server("127.0.0.1", 0, self.folder / "db", self.key)))

    def until(self, predicate, seconds=10):
        from PyQt5.QtTest import QTest
        deadline = time.monotonic() + seconds
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(predicate(), "等待窗口操作完成超时")

    def test_customer_upgrade_asks_only_for_the_code(self):
        from PyQt5.QtWidgets import QInputDialog
        from customer_writer import CustomerWriter

        RemoteImageClient(self.url, self.key, sealing_key=KEY).publish_firmware(APP, "DAPlink.bin", "fw-1")
        self.enterContext(patch("customer_writer.upgrade_firmware", offline_upgrade))
        devices = Factory()
        ui = CustomerWriter(device_factory=devices)
        self.addCleanup(ui.close)
        ui.address.setText(self.url)
        self.assertTrue(ui.upgrade.isEnabled())
        self.assertFalse(ui.pull.isEnabled())
        with patch.object(QInputDialog, "getText", return_value=("fw-1", False)):
            ui.upgrade.click()
        self.assertIn("固件升级已取消", ui.log.toPlainText())
        with patch.object(QInputDialog, "getText", return_value=("fw-1", True)):
            ui.upgrade.click()
            self.until(lambda: ui.worker is None)
        self.assertIn(DEVICE_HINT, ui.log.toPlainText())
        devices.devices = [FakeDevice(), FakeDevice(result=ok())]
        with patch.object(QInputDialog, "getText", return_value=("fw-1", True)):
            ui.upgrade.click()
            self.until(lambda: ui.worker is None)
        log = ui.log.toPlainText()
        self.assertIn(f"升级成功，烧录码 {CHECKSUM:08X}", log)
        self.assertIn(f"固件升级完成，烧录码 {CHECKSUM:08X}", ui.statusBar().currentMessage())
        self.assertNotIn("fw-1", log)

    def test_upload_dialog_shows_burn_code_and_publishes_ciphertext(self):
        import firmware_upload_dialog
        from firmware_upload_dialog import FirmwareUploadDialog

        good, bad = self.folder / "DAPlink.bin", self.folder / "boot.bin"
        good.write_bytes(APP)
        bad.write_bytes(struct.pack("<II", 0x20003000, 0x08000101) + bytes(64))
        files = [str(bad), str(good)]
        dialog = FirmwareUploadDialog(open_file=lambda: files.pop(0))
        self.addCleanup(dialog.close)
        dialog.edit_server.setText(self.url)
        dialog.edit_key.setText(self.key)
        dialog.edit_code.setText("fw-code")
        self.assertFalse(dialog.btn_upload.isEnabled())
        dialog.btn_open.click()
        self.assertIn("无法使用 boot.bin", dialog.log.toPlainText())
        self.assertFalse(dialog.btn_upload.isEnabled())
        dialog.btn_open.click()
        self.assertEqual(dialog.lbl_code.text(), burn_code(CHECKSUM))
        self.assertTrue(dialog.btn_upload.isEnabled())
        sealed = lambda url, publisher_key: RemoteImageClient(url, publisher_key, sealing_key=KEY)
        with patch.object(firmware_upload_dialog, "RemoteImageClient", sealed):
            dialog.btn_upload.click()
            self.until(lambda: dialog.worker is None)
        log = dialog.log.toPlainText()
        self.assertIn(f"上传成功：DAPlink.bin，烧录码 {burn_code(CHECKSUM)}", log)
        self.assertNotIn("fw-code", log)
        package, info = ImageReader(self.url).download_firmware("fw-code")
        self.assertEqual(info["checksum"], CHECKSUM)
        self.assertNotIn(APP[8:64], package)

    def test_full_version_toolbar_opens_the_upload_dialog(self):
        import daplink_manager
        from firmware_upload_dialog import FirmwareUploadDialog

        window = daplink_manager.DAPLinkManager()
        self.addCleanup(window.close)
        self.assertEqual(window.btn_firmware_upload.text(), "上传升级文件")
        with patch.object(FirmwareUploadDialog, "exec_", return_value=0) as shown:
            window.btn_firmware_upload.trigger()
        shown.assert_called_once()


if __name__ == "__main__":
    unittest.main()
