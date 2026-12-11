"""USB power-cycle and sealed local injection; no test opens a real USB device."""
import os
import struct
import tempfile
import threading
import time
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import daplink_manager as host
import image_tool as table
import probe_device as wire
from intelhex import IntelHex
from local_program import LoadedProgram
from note_font import NAME_DIR, build_filename, build_note, note_path
from publisher_seal import _seal_asset
from remote_image_device import ALGO, BIN, CHANNEL_B, CHANNEL_SET, DOWNLOAD
from sealed_image import ASSET_ROLES, SEALED_HEADER, SEALED_MAGIC, SEALED_OPT_PRESENT
from test_remote_image_device import MemoryProbe
from PyQt5.QtTest import QSignalSpy, QTest
from PyQt5.QtWidgets import QApplication, QDialog, QFileDialog


TEST_KEY = bytes(range(32))
OK, ERR = bytes([wire.STATUS_OK]), bytes([wire.STATUS_ERR])


class SimulatedUSB:
    """Map WinUSB packets to the existing FatFs/image/quota model, initially empty."""
    def __init__(self, serial='TEST-01'):
        self.serial = serial
        self.other_devices = []
        self.powered = True
        self.generation = 1
        self.packets = []
        self.status_reply = bytes(10)
        self.drop_reply = self.hold_command = self.reject_command = None
        self.held, self.release = threading.Event(), threading.Event()
        self.storage = MemoryProbe()
        self.storage.valid = False
        self.storage.current = self.storage.saved = table.IMAGE_ID_NONE
        self.storage.seq = 0
        self.quota_fault = self.supports_file_sha256 = False
        self.upload_path = self.read_path = None
        self.closed_uploads = []

    def _reply(self, packet):
        cmd, arg = packet[0], packet[1:]
        fs = self.storage
        if cmd == self.reject_command:
            return ERR
        if cmd == wire.CMD_GET_STATUS:
            return self.status_reply
        if cmd == wire.CMD_LIST_DIR:
            return OK if arg.decode().lower() in fs.directories else ERR
        if cmd == wire.CMD_MKDIR:
            try:
                fs.mkdir(arg.decode().lower())
            except FileNotFoundError:
                return ERR
            return OK
        if cmd == wire.CMD_OPEN_WRITE:
            path = arg[4:].decode().lower()
            if path.rsplit('/', 1)[0] + '/' not in fs.directories:
                return ERR
            self.upload_path, self.upload_size = path, struct.unpack_from('<I', arg)[0]
            self.upload_data = bytearray()
            fs.current = table.IMAGE_ID_NONE
            return OK
        if cmd == wire.CMD_WRITE_DATA and self.upload_path is not None:
            self.upload_data.extend(arg)
            return OK
        if cmd == wire.CMD_CLOSE_FILE and self.upload_path is not None:
            path, self.upload_path = self.upload_path, None
            if len(self.upload_data) != self.upload_size:
                return ERR
            data = bytes(self.upload_data)
            self.closed_uploads.append((path, data))
            fs.push_bytes(path, data)
            return OK
        if cmd == wire.CMD_OPEN_READ:
            path = arg.decode().lower()
            size = fs.file_size(path)
            if size is None:
                return ERR
            self.read_path, self.offset = path, 0
            return OK + struct.pack('<I', size)
        if cmd == wire.CMD_READ_DATA and self.read_path is not None:
            data = fs.files[self.read_path]
            chunk = data[self.offset:self.offset + arg[0]]
            self.offset += len(chunk)
            return bytes([wire.STATUS_EOF if self.offset == len(data) else wire.STATUS_OK]) + chunk
        if cmd == wire.CMD_CLOSE_FILE and self.read_path is not None:
            self.read_path = None
            return OK
        if cmd == wire.CMD_DELETE_FILE:
            path = arg.decode().lower()
            if path not in fs.files:
                return ERR
            fs.rm(path)
            return OK
        if cmd == wire.CMD_STAGE_ALGORITHM:
            fs.stage_algorithm(arg.decode('ascii'))
            return OK
        if cmd == table.CMD_SEALED_IMAGE_READY:
            return OK if fs.sealed_image_supported else ERR
        if cmd == table.CMD_FILE_SHA256:
            if not self.supports_file_sha256 or self.upload_path is not None or self.read_path is not None:
                return ERR
            data = fs.files.get(arg.decode('ascii').lower(), b'')
            if not data.startswith(SEALED_MAGIC):
                return ERR
            return OK + struct.pack('<I', len(data)) + sha256(data).digest()
        if cmd == table.CMD_IMAGE_INFO:
            caps = table.IMAGE_CAP_DISPLAY_NAME | (table.IMAGE_CAP_FILE_SHA256 if self.supports_file_sha256 else 0)
            return (OK + bytes([table.IMAGE_BANK_VERSION, table.IMAGE_SLOTS, fs.current, int(fs.valid)])
                    + struct.pack('<I', fs.seq) + bytes([caps]))
        if cmd == table.CMD_IMAGE_GET_RECORD:
            slot, offset = arg
            record = fs.image_get_record(slot)[offset:offset + wire.MAX_DATA]
            return OK + bytes([len(record)]) + record
        if cmd == table.CMD_GET_FREE:
            capacity = fs.get_free()
            return OK + struct.pack('<II', capacity['free_kb'], capacity['total_kb'])
        if cmd == table.CMD_IMAGE_COMMIT:
            result = fs.image_commit(*struct.unpack('<II', arg))  # Parses and CRC-checks stg.dat.
            return OK + struct.pack('<BIBI', result['detail'], result['new_seq'],
                                    result['current'], result['bank_crc'])
        if cmd == table.CMD_IMAGE_ABORT:
            result = fs.image_abort()
            self.upload_path = self.read_path = None
            return OK + bytes([result['detail'], result['current']])
        if cmd == table.CMD_QUOTA_PEEK:
            result = fs.quota_peek(arg.decode('ascii'))
            return OK + struct.pack('<BBI', result['enabled'], result['known'], result['remaining'])
        if cmd in (wire.CMD_SET_BURN_QUOTA, wire.CMD_GET_BURN_QUOTA):
            if cmd == wire.CMD_SET_BURN_QUOTA:
                enabled, remaining = struct.unpack_from('<BI', arg)
                quota = fs.set_burn_quota(bool(enabled), remaining, arg[5:].decode('ascii'))
            else:
                quota = fs.get_burn_quota(arg.decode('ascii') or None)
            return OK + struct.pack('<BBBI', 2, quota['enabled'], self.quota_fault, quota['remaining'])
        raise AssertionError(f'unexpected USB command: 0x{cmd:02x}')

    def find(self, *, find_all=False, custom_match=None, **kwargs):
        devices = (unit.descriptor() for unit in (self, *self.other_devices) if unit.powered)
        matches = (dev for dev in devices if custom_match is None or custom_match(dev))
        return matches if find_all else next(matches, None)

    def descriptor(self):
        generation = self.generation
        packet = b''

        def check_handle():
            if not self.powered or generation != self.generation:
                raise wire.usb.core.USBError('stale endpoint', errno=5)

        def write(data, timeout):
            nonlocal packet
            check_handle()
            packet = bytes(data)
            self.packets.append((generation, packet))
            return len(packet)

        def read(size, timeout):
            check_handle()
            if packet[0] == self.hold_command:
                self.held.set()
                if not self.release.wait(5):
                    raise AssertionError('test did not release transfer')
                check_handle()
            reply = self._reply(packet)
            if packet[0] == self.drop_reply:
                self.drop_reply = None
                self.upload_path = self.read_path = None
                self.generation += 1  # Apply the command, then lose its ACK, even for COMMIT.
                check_handle()
            return reply

        endpoints = [Mock(bEndpointAddress=wire.EP_OUT, write=write),
                     Mock(bEndpointAddress=wire.EP_IN, read=read)]
        dev = Mock(serial_number=self.serial, bus=1, port_numbers=(4, 1))
        dev.is_kernel_driver_active.return_value = False
        dev.get_active_configuration.return_value = {(wire.CUSTOMBULK_INTERFACE, 0): endpoints}
        return dev

    def requests(self, command):
        return [packet for _, packet in self.packets if packet[0] == command]

    def record(self, slot):
        return table.unpack_record(self.storage.records[slot])


def assert_sealed_install(test, usb, image):
    """Verify each stored asset against the local snapshot and the revision actually sent."""
    fs = usb.storage
    rec = usb.record(image.slot)
    test.assertTrue(rec['valid'])
    test.assertEqual((rec['id'], rec['chip'], rec['desc'], rec['checksum']),
                     (image.slot, image.chip, image.desc, 0))
    expected_flags = table.IMAGE_REC_VALID | table.IMAGE_REC_SEALED | table.IMAGE_REC_DISPLAY_NAME
    if image.opt is not None:
        expected_flags |= table.IMAGE_REC_OPT
    if image.channel_b is not None:
        expected_flags |= CHANNEL_SET | (CHANNEL_B if image.channel_b else 0)
    test.assertEqual(rec['flags'], expected_flags)
    test.assertRegex(rec['bin'], rf'^{image.slot:03d}_r[0-9a-f]{{12}}\.bin$')
    test.assertRegex(rec['algo'], r'^rimg-a-[0-9a-f]{12}\.bin$')
    test.assertEqual(fs.files[DOWNLOAD + rec['bin'] + '.nam'], image.program_name.encode('ascii'))
    paths = {'algorithm': ALGO + rec['algo'], 'program': BIN + rec['bin']}
    opt_path = BIN + table.opt_name_for(rec['bin'])
    if image.opt is not None:
        paths['opt'] = opt_path
    else:
        test.assertNotIn(opt_path, fs.files)
    revision = SEALED_HEADER.unpack_from(fs.files[paths['program']])[1]
    policy = SEALED_OPT_PRESENT if image.opt is not None else 0
    for kind, path in paths.items():
        plain = getattr(image, kind)
        expected = _seal_asset(plain, TEST_KEY, revision, image.slot, ASSET_ROLES[kind] | policy)
        test.assertEqual(fs.files[path], expected, kind)
        test.assertNotEqual(fs.files[path], plain, kind)
    # Include files since removed: no transient plaintext asset copies were sent.
    for path, payload in usb.closed_uploads:
        if path.startswith((BIN, ALGO)):
            test.assertTrue(payload.startswith(SEALED_MAGIC), path)
    test.assertEqual(fs.balances[rec['bin']], (image.quota_enabled, image.quota_remaining))
    test.assertEqual(fs.batch_stats[rec['bin']], (image.quota_remaining, 0))
    test.assertEqual(fs.current, image.slot)
    return rec


class HostReconnectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.usb = SimulatedUSB()
        self.discovery = self.enterContext(patch.object(wire.usb.core, 'find', side_effect=self.usb.find))
        self.dispose = self.enterContext(patch.object(wire.usb.util, 'dispose_resources'))
        self.key = self.enterContext(patch('publisher_secret.load_sealing_key', return_value=TEST_KEY))
        self.device = wire.DAPLinkDevice()
        self.bin = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'demo.bin'
        self.bin.write_bytes(b'host test')

    def until(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            QTest.qWait(5)
        self.fail('timed out waiting for Qt/USB condition')

    def window(self):
        window = host.DAPLinkManager()
        self.addCleanup(window.close)
        return window

    def image(self, slot=0, desc='', channel_b=True, quota=(True, 12), opt=None, note=None):
        return LoadedProgram.from_file(self.bin).as_remote_image(
            slot, 'MM32G0001A', desc, channel_b, *quota, opt, note=note)

    def install(self, image, display=None):
        worker = host.LocalImageWorker(self.device, image.slot, image, display or self.bin.name)
        results = QSignalSpy(worker.finished)
        worker.start()
        self.assertTrue(worker.wait(5000))
        self.until(lambda: len(results) == 1)
        return tuple(results[0])

    def test_status_requires_a_valid_reply_but_busy_is_alive(self):
        self.device.connect()
        for resp in (bytes(10), bytes([wire.STATUS_BUSY])):
            self.usb.status_reply = resp
            self.device.ensure_connection()
        self.assertEqual(self.discovery.call_count, 1)
        for resp in (b'', bytes(1), bytes(11), ERR, bytes([wire.STATUS_BUSY, 0])):
            with self.subTest(resp=resp), self.assertRaises(ConnectionError):
                self.usb.status_reply = resp
                self.device.check_status()
        self.assertTrue(all(p == bytes([wire.CMD_GET_STATUS]) for _, p in self.usb.packets))

    def test_first_import_after_reboot_commits_sealed_assets_with_local_settings(self):
        self.device.connect()
        for enabled, count, channel in ((True, 37, True), (False, 88, False), (True, 0, True)):
            with self.subTest(enabled=enabled, count=count):
                old_handle = self.device.dev
                self.usb.generation += 1
                self.usb.packets.clear()
                image = self.image(quota=(enabled, count), channel_b=channel)
                ok, message = self.install(image)
                self.assertTrue(ok, message)
                self.dispose.assert_any_call(old_handle)
                self.assertEqual(self.usb.packets[0], (self.usb.generation, bytes([wire.CMD_GET_STATUS])))
                rec = assert_sealed_install(self, self.usb, image)
                limit = (bytes([wire.CMD_SET_BURN_QUOTA, enabled]) + struct.pack('<I', count if enabled else 0)
                         + rec['bin'].encode('ascii'))
                self.assertEqual(self.usb.requests(wire.CMD_SET_BURN_QUOTA), [limit])
                self.assertEqual(len(self.usb.requests(table.CMD_IMAGE_COMMIT)), 1)

    def test_nx32f002ts_download_replaces_ciphertext_read_packets_with_three_digests(self):
        image = LoadedProgram(self.bin.name, bytes(range(256)) * 128).as_remote_image(
            2, 'MM32SPIN0230', '', False, True, 12, b'\xa5\x5a\x00\xff')
        read_counts = []
        for supports_digest in (False, True):
            self.device.disconnect()
            self.usb = SimulatedUSB()
            self.usb.supports_file_sha256 = supports_digest
            self.discovery.side_effect = self.usb.find
            ok, message = self.install(image)
            self.assertTrue(ok, message)
            rec = assert_sealed_install(self, self.usb, image)
            read_counts.append(len(self.usb.requests(wire.CMD_READ_DATA)))
            digests = self.usb.requests(table.CMD_FILE_SHA256)
            expected = [(ALGO + rec['algo']), (BIN + rec['bin']), (BIN + table.opt_name_for(rec['bin']))]
            self.assertEqual([packet[1:].decode('ascii') for packet in digests], expected if supports_digest else [])
            self.assertEqual(len(self.usb.requests(table.CMD_IMAGE_COMMIT)), 1)
        ciphertext_reads = sum((len(self.usb.storage.files[path]) + wire.MAX_DATA - 1) // wire.MAX_DATA
                               for path in expected)
        self.assertGreater(ciphertext_reads, 600)
        self.assertEqual(read_counts[0] - read_counts[1], ciphertext_reads)

    def test_advertised_digest_error_or_mismatch_never_falls_back_or_commits(self):
        ok, message = self.install(self.image())
        self.assertTrue(ok, message)
        original_records = self.usb.storage.records.copy()
        self.usb.supports_file_sha256 = True
        reply = self.usb._reply
        for change in (lambda _: ERR, lambda r: r[:1] + bytes(4) + r[5:],
                       lambda r: r[:-1] + bytes([r[-1] ^ 1])):
            with self.subTest(change=change):
                self.usb.packets.clear()

                def fail_digest(packet):
                    result = reply(packet)
                    return change(result) if packet[0] == table.CMD_FILE_SHA256 else result

                with patch.object(self.usb, '_reply', side_effect=fail_digest):
                    ok, message = self.install(self.image(slot=1))
                self.assertFalse(ok, message)
                self.assertIn('回读', message)
                self.assertEqual(len(self.usb.requests(table.CMD_FILE_SHA256)), 1)
                self.assertFalse(self.usb.requests(wire.CMD_READ_DATA))
                self.assertFalse(self.usb.requests(wire.CMD_SET_BURN_QUOTA))
                self.assertFalse(self.usb.requests(table.CMD_IMAGE_COMMIT))
                self.assertEqual(self.usb.storage.current, 0)
                self.assertEqual(self.usb.storage.records, original_records)

    def test_replacing_a_numbered_slot_preserves_others_and_uses_fresh_ciphertext(self):
        saved = {}
        for slot, desc, channel in ((0, 'A', False), (99, 'B', True), (0, 'A rev2', True)):
            image = self.image(slot, desc, channel, opt=b'\xa5\x5a\x00\xff')
            before = dict(self.usb.storage.files)
            ok, message = self.install(image)
            self.assertTrue(ok, message)
            rec = assert_sealed_install(self, self.usb, image)
            for other, prior in saved.items():
                if other != slot:
                    self.assertEqual(self.usb.record(other), prior)
                    for path in (BIN + prior['bin'], BIN + table.opt_name_for(prior['bin']), ALGO + prior['algo']):
                        self.assertEqual(self.usb.storage.files[path], before[path])
                else:
                    self.assertNotEqual(rec['bin'], prior['bin'])
                    self.assertNotEqual(self.usb.storage.files[BIN + rec['bin']], before[BIN + prior['bin']])
                    self.assertNotIn(BIN + prior['bin'], self.usb.storage.files)
            saved[slot] = rec
        self.assertEqual(self.usb.storage.seq, 3)
        self.assertEqual({i for i in range(table.IMAGE_SLOTS) if self.usb.record(i)['valid']}, {0, 99})

    def test_unsupported_device_quota_fault_or_missing_key_never_falls_back(self):
        for supported, fault, key_error, text in ((False, False, None, '密封镜像'),
                                                   (True, True, None, '清空烧录器存储'),
                                                   (True, False, RuntimeError('无密钥'), '无密钥')):
            with self.subTest(supported=supported, fault=fault):
                self.usb.packets.clear()
                self.usb.storage.sealed_image_supported = supported
                self.usb.quota_fault = fault
                self.key.side_effect = key_error
                self.key.reset_mock()
                ok, message = self.install(self.image())
                self.assertFalse(ok)
                self.assertIn(text, message)
                if not supported or fault:
                    self.key.assert_not_called()
                for cmd in (wire.CMD_STAGE_ALGORITHM, wire.CMD_OPEN_WRITE, wire.CMD_SET_BURN_QUOTA,
                            table.CMD_IMAGE_COMMIT, 0x0c, 0x16):  # Retired plaintext commands.
                    self.assertFalse(self.usb.requests(cmd))

    def test_invalid_note_or_oversized_program_stops_before_device_writes(self):
        window = self.window()
        self.until(window._can_use_usb)
        window.cmb_chip.setCurrentText('NX32F002TS')
        for note, size in (('汉' * 17, 1), ('', table.IMAGE_FW_MAX + 1)):
            with self.subTest(note=note, size=size):
                window.loaded_program = LoadedProgram('demo.bin', bytes(size))
                window.edit_image_desc.setText(note)
                with patch.object(host.QMessageBox, 'warning') as warning:
                    window._on_inject_program()
                    warning.assert_called_once()
                self.assertFalse(self.usb.requests(wire.CMD_OPEN_WRITE))
                self.assertFalse(self.usb.requests(wire.CMD_SET_BURN_QUOTA))
                self.assertFalse(window.import_in_progress)

    def test_gui_keeps_indeterminate_progress_until_commit_is_confirmed(self):
        window = self.window()
        self.until(window._can_use_usb)
        window.cmb_chip.setCurrentText('NX32F002TS')
        window.loaded_program = LoadedProgram.from_file(self.bin)
        self.usb.hold_command = table.CMD_IMAGE_COMMIT
        self.usb.supports_file_sha256 = True
        with patch.object(host.QMessageBox, 'information') as done:
            window._on_inject_program()
            try:
                self.until(lambda: self.usb.held.is_set() and '提交镜像' in window.statusBar().currentMessage())
                self.assertEqual((window.progress.minimum(), window.progress.maximum()), (0, 0))
                self.assertTrue(window.import_in_progress)
                done.assert_not_called()
            finally:
                self.usb.release.set()
                self.until(lambda: not window._usb_busy)
        done.assert_called_once()
        self.assertIn('耗时', done.call_args.args[2])
        self.assertIn('设备认证并提交镜像', window.statusBar().toolTip())

    def test_gui_imports_hex_with_selected_model_note_and_exact_opt(self):
        window = self.window()
        self.until(window._can_use_usb)
        window.cmb_chip.setCurrentText('NX32F002TS')
        window.cmb_image.setCurrentText('006')
        note = ' Board/rev.B (003) #19 '
        window.edit_image_desc.setText(note)
        window.chk_channel_b.setChecked(True)
        window.chk_quota.setChecked(True)
        window.spin_quota.setValue(39)
        rpo = window._opt_widgets['RPO']
        rpo.setCurrentIndex((rpo.currentIndex() + 1) % rpo.count())
        opt = bytes(window._build_opt_bytes())
        ih = IntelHex()
        ih[0x8000000], ih[0x8000002] = 0x12, 0x34
        hex_file = self.bin.with_suffix('.hex')
        ih.write_hex_file(str(hex_file))
        original_bin = self.bin.read_bytes()
        with patch.object(QFileDialog, 'getOpenFileName', return_value=(str(hex_file), '')) as picker, \
                patch.object(host.QMessageBox, 'information') as done, \
                patch.object(host.QMessageBox, 'warning') as warning:
            window.btn_load_program.trigger()
            self.assertEqual(window.lbl_loaded_program.text(), f'文件名：{hex_file.name}')
            self.assertEqual(window.lbl_flash_used.text(), '3 字节')
            self.assertEqual(window.lbl_file_checksum.text(), '0x00000145')
            hex_file.unlink()
            window.btn_inject_program.click()
            self.until(lambda: not window._usb_busy)
            picker.assert_called_once()
            self.assertFalse(warning.called, warning.call_args)
            self.assertIn('006', done.call_args.args[2])
        note_bank = build_note(note.strip())[0]
        expected = LoadedProgram('demo.bin', b'\x12\xff\x34').as_remote_image(
            6, 'MM32SPIN0230', note.strip(), True, True, 39, opt, note=note_bank)
        assert_sealed_install(self, self.usb, expected)
        self.assertEqual(self.usb.storage.files[note_path(6)], note_bank)
        self.assertEqual(window.lbl_file_checksum.text(), '0x00000145')
        self.assertEqual(self.bin.read_bytes(), original_bin)

    def test_chinese_name_and_note_are_plain_and_bound_to_sealed_local_image(self):
        source = self.bin.with_name('风扇控制器测试版本甲乙_Release.bin')
        source.write_bytes(self.bin.read_bytes())
        window = self.window()
        self.until(window._can_use_usb)
        window.cmb_chip.setCurrentText('NX32F002TS')
        with patch.object(QFileDialog, 'getOpenFileName', return_value=(str(source), '')), \
                patch.object(host.QMessageBox, 'information'), patch.object(host.QMessageBox, 'warning') as warning:
            window.btn_load_program.trigger()
            for slot, note in ((0, ''), (6, '自定义备注')):
                with self.subTest(slot=slot):
                    window.cmb_image.setCurrentText(f'{slot:03d}')
                    window.edit_image_desc.setText(note)
                    self.assertEqual(window.btn_inject_program.text(), f'下载到 {slot:03d} 号镜像')
                    window.btn_inject_program.click()
                    self.until(lambda: not window._usb_busy)
                    self.assertFalse(warning.called, warning.call_args)
                    rec = assert_sealed_install(self, self.usb, window._build_remote_image(slot))
                    fs = self.usb.storage.files
                    self.assertEqual(fs[NAME_DIR + rec['bin']], build_filename(source.name, table.sum32(source.read_bytes())))
                    if note:
                        self.assertEqual(fs[note_path(slot)], build_note(note)[0])
                        self.assertEqual(rec['desc'], 'CN NOTE')
                    else:
                        self.assertNotIn(note_path(slot), fs)

    def test_failed_replacement_restores_prior_slot_and_removes_new_name_bank(self):
        original = self.image(slot=6)
        ok, message = self.install(original, '第一版.bin')
        self.assertTrue(ok, message)
        old_record = self.usb.record(6)
        fs = self.usb.storage
        assets = {p: v for p, v in fs.files.items() if p.startswith((BIN, ALGO, NAME_DIR))}
        self.usb.reject_command = wire.CMD_SET_BURN_QUOTA  # After writing and reading the new NXFN bank.
        self.bin.write_bytes(b'second payload')
        ok, message = self.install(self.image(slot=6), '第二版.bin')
        self.assertFalse(ok, message)
        self.assertTrue(self.usb.requests(table.CMD_IMAGE_ABORT))
        self.assertEqual(fs.current, 6)
        self.assertEqual(self.usb.record(6), old_record)
        self.assertEqual({p: v for p, v in fs.files.items() if p.startswith((BIN, ALGO, NAME_DIR))}, assets)
        self.assertEqual(len([p for p, _ in self.usb.closed_uploads if p.startswith(NAME_DIR)]), 2)

    def test_lost_ack_does_not_reconnect_or_replay_writes(self):
        for command in (wire.CMD_WRITE_DATA, wire.CMD_SET_BURN_QUOTA, table.CMD_IMAGE_COMMIT):
            with self.subTest(command=command):
                self.device.connect()
                self.usb.packets.clear()
                self.discovery.reset_mock()
                self.usb.drop_reply = command
                ok, message = self.install(self.image())
                self.assertFalse(ok, message)
                self.assertTrue(message)
                self.assertEqual(len(self.usb.requests(command)), 1)
                self.discovery.assert_not_called()
                if command != table.CMD_IMAGE_COMMIT:
                    self.assertFalse(self.usb.requests(table.CMD_IMAGE_COMMIT))
                else:
                    self.assertEqual(self.usb.storage.seq, 1)  # COMMIT was executed exactly once.

    def poll_once(self, window):
        window._poll_connection()
        self.until(lambda: window._connection_job is None)

    def test_startup_discovers_late_device_without_manual_actions(self):
        self.usb.powered = False
        window = self.window()
        self.assertEqual([a.text() for a in window.toolbar.actions() if not a.isSeparator()],
                         ['U盘', '主界面', '打开Flash文件', 'OPT 配置', '上传升级文件'])
        self.assertFalse(hasattr(window, 'btn_connect'))
        self.assertFalse(hasattr(window, 'btn_disconnect'))
        self.assertTrue(window._connection_timer.isActive())
        self.until(lambda: window.lbl_status_text.text() == '等待烧录器重新连接…')
        self.assertFalse(window.btn_disk.isEnabled())
        self.assertTrue(window.btn_remote_image.isEnabled())
        self.usb.powered = True
        window._connection_timer.setInterval(40)
        self.until(window._can_use_usb)
        self.assertEqual(window.device.identity, ('serial', self.usb.serial))
        self.assertEqual(window.lbl_status_text.text(), '已连接')

    def test_idle_replacement_waits_for_absence_and_still_prefers_the_original(self):
        window = self.window()
        self.until(window._can_use_usb)
        window._connection_timer.stop()  # Drive ticks to distinguish individual discovery attempts.
        replacement = SimulatedUSB('TEST-02')
        replacement.other_devices.append(self.usb)  # The alternative is enumerated first.
        self.discovery.side_effect = replacement.find
        original = ('serial', self.usb.serial)

        self.usb.status_reply = ERR
        for _ in range(3):
            self.poll_once(window)
        self.assertFalse(window._can_use_usb())
        self.assertEqual(window.device.identity, original)
        self.assertFalse(replacement.packets)  # USB status failure is not physical absence.

        self.usb.powered = False
        self.poll_once(window)
        self.assertEqual(window.device.identity, original)
        self.assertFalse(replacement.packets)  # First missed enumeration only starts the grace period.
        self.usb.status_reply = OK + bytes(9)
        self.usb.powered = True
        self.poll_once(window)
        self.assertTrue(window._can_use_usb())
        self.assertEqual(window.device.identity, original)
        self.assertFalse(replacement.packets)

        self.usb.powered = False
        self.poll_once(window)  # Stale handle.
        self.poll_once(window)  # Pinned discovery finds no original device.
        self.assertFalse(replacement.packets)
        self.poll_once(window)
        self.assertTrue(window._can_use_usb())
        self.assertEqual(window.device.identity, ('serial', replacement.serial))
        self.assertEqual(replacement.requests(wire.CMD_GET_STATUS), [bytes([wire.CMD_GET_STATUS])])

    def test_replacement_rejects_ambiguous_identity_and_keeps_pin_on_invalid_status(self):
        self.device.connect()
        original = self.device.identity
        self.usb.powered = False
        replacement = SimulatedUSB(None)
        self.usb.other_devices = [replacement]
        with self.assertRaises(wire.ProgrammerNotFound):
            self.device.connect(allow_replacement=True)
        unknown = SimulatedUSB('TEST-03')
        replacement.serial = 'TEST-02'
        self.usb.other_devices.append(unknown)
        with self.assertRaises(wire.ProgrammerNotFound):
            self.device.connect(allow_replacement=True)
        self.assertFalse(replacement.packets or unknown.packets)
        unknown.powered = False
        replacement.status_reply = ERR
        with self.assertRaisesRegex(ConnectionError, '设备状态响应无效'):
            self.device.connect(allow_replacement=True)
        self.assertEqual(self.device.identity, original)
        self.assertFalse(self.device.is_connected())

    def test_operation_does_not_reconnect_to_a_different_serial(self):
        self.device.connect()
        original = self.device.identity
        self.usb.powered = False
        replacement = SimulatedUSB('TEST-02')
        self.usb.other_devices = [replacement]
        ok, message = self.install(self.image())
        self.assertFalse(ok)
        self.assertIn('未找到烧录器', message)
        self.assertEqual(self.device.identity, original)
        self.assertFalse(replacement.packets)

    def test_startup_and_polling_are_paused_while_a_modal_is_open(self):
        window = self.window()
        dialog = QDialog(window)
        self.addCleanup(dialog.close)
        dialog.setModal(True)
        dialog.show()
        self.assertIs(QApplication.activeModalWidget(), dialog)
        window._connection_timer.setInterval(40)
        ticks = QSignalSpy(window._connection_timer.timeout)
        self.until(lambda: len(ticks) >= 2)
        self.discovery.assert_not_called()
        dialog.close()
        self.until(window._can_use_usb)

    def test_close_before_initial_poll_cancels_discovery(self):
        window = self.window()
        window._connection_timer.setInterval(40)
        self.assertTrue(window.close())
        self.assertFalse(window._startup_connection_timer.isActive())
        self.assertFalse(window._connection_timer.isActive())
        QTest.qWait(100)
        self.discovery.assert_not_called()

    def test_close_joins_in_flight_probe_before_disposing_handle(self):
        window = self.window()
        self.until(window._can_use_usb)
        self.usb.hold_command = wire.CMD_GET_STATUS
        window._poll_connection()
        self.until(self.usb.held.is_set)
        job = window._connection_job
        handle = window.device.dev
        release = threading.Timer(0.05, self.usb.release.set)
        release.start()
        try:
            self.assertFalse(window._can_use_usb())
            self.assertTrue(window.close())
            self.assertTrue(self.usb.release.is_set())
            self.assertFalse(job.isRunning())
        finally:
            self.usb.release.set()
            release.join()
        self.dispose.assert_called_once_with(handle)
        self.assertIsNone(window._connection_job)
        self.assertFalse(window.device.is_connected())
        self.assertFalse(window._connection_timer.isActive())
        self.app.processEvents()  # The queued finished callback may arrive after close.
        self.dispose.assert_called_once_with(handle)

    def test_gui_auto_reconnect_preserves_settings_and_pauses_during_transfer(self):
        window = self.window()
        window._connection_timer.setInterval(40)
        try:
            with patch.object(QFileDialog, 'getOpenFileName', return_value=(str(self.bin), '')):
                window.btn_load_program.trigger()
            window.cmb_chip.setCurrentIndex(1)
            self.until(window.btn_inject_program.isEnabled)
            window.chk_quota.setChecked(True)
            window.spin_quota.setValue(63)
            window.cmb_image.setCurrentIndex(window.cmb_image.findData(0))
            window.edit_image_desc.setText('REV-A')
            self.usb.powered = False
            self.until(lambda: window._connection_job is None and not window._can_use_usb())
            self.assertTrue(window.btn_load_program.isEnabled())
            self.assertEqual(window.lbl_status_text.text(), '等待烧录器重新连接…')
            self.usb.generation += 1
            self.usb.powered = True
            self.until(window.btn_inject_program.isEnabled)
            self.assertTrue(window.chk_quota.isChecked())
            self.assertEqual(window.spin_quota.value(), 63)
            self.assertEqual(window.cmb_image.currentData(), 0)
            self.assertEqual(window.edit_image_desc.text(), 'REV-A')
            self.assertFalse(self.usb.requests(table.CMD_IMAGE_INFO))
            self.assertFalse(self.usb.requests(table.CMD_IMAGE_GET_RECORD))

            self.usb.hold_command = wire.CMD_WRITE_DATA
            information = self.enterContext(patch.object(host.QMessageBox, 'information'))
            warning = self.enterContext(patch.object(host.QMessageBox, 'warning'))
            window.btn_inject_program.click()
            self.until(self.usb.held.is_set)
            probes = len(self.usb.requests(wire.CMD_GET_STATUS))
            ticks = QSignalSpy(window._connection_timer.timeout)
            self.until(lambda: len(ticks) >= 2)
            self.assertEqual(len(self.usb.requests(wire.CMD_GET_STATUS)), probes)
            self.assertFalse(window.btn_inject_program.isEnabled())
            self.assertFalse(window.close())  # The active transfer owns the handle until it finishes.
            self.usb.release.set()
            self.until(window.btn_inject_program.isEnabled)
            self.assertFalse(warning.called, warning.call_args)
            self.assertIn('000', information.call_args.args[2])
        finally:
            self.usb.release.set()
            window._connection_timer.stop()
            self.until(lambda: not window._usb_busy)


if __name__ == '__main__':
    unittest.main(verbosity=2)
