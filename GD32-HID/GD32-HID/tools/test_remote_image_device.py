"""Selected image transfers against an in-memory model of the USB/FatFs device."""
import struct
import unittest
from dataclasses import replace

from image_tool import IMAGE_REC_DISPLAY_NAME, bank_crc, empty_record, pack_record, parse_bank, unpack_record


ALG = "0:/download/firmware/"
BIN = "0:/download/bin/"
DOWNLOAD = "0:/download/"
STAGE = "0:/download/stg.dat"
ALGORITHM = struct.pack("<17I", *([0] * 13 + [16, 1, 0x1FFFF800, 8])) + bytes(range(16))
PROGRAM = b"\x01\x03\x07"
OPT = b"\x7f\x80"


class MemoryProbe:
    def __init__(self):
        self.records = [empty_record(i) for i in range(100)]
        self.files = {}
        self.balances = {}
        self.batch_stats = {}  # A missing entry represents unknown historical total/used.
        self.staged_algorithm = ""
        self.import_program = None
        self.import_consumed = False
        self.connected = True
        self.sealed_image_supported = True
        self.supports_display_name = True
        self.valid = True
        self.saved = self.current = 1
        self.seq = 4
        self.free_kb = 8000
        self.written = []
        self.fail_push = None
        self.short_read = None
        self.bad_apply = False
        self.fail_after_commit = False
        self.bound_quota = None
        self.quota_switches = 0
        self.directories = {"0:/", "0:/download/", BIN, ALG}

    def ensure_connection(self):
        if not self.connected:
            raise ConnectionError("unplugged")

    def is_connected(self):
        return self.connected

    def check_sealed_image_support(self):
        self.ensure_connection()
        if not self.sealed_image_supported:
            raise RuntimeError("烧录器未启用当前密封镜像，请联系发布方检查固件或配置")

    def image_info(self):
        return dict(version=1, slots=100, current=self.current, seq=self.seq,
                    flags=int(self.valid), display_name=self.supports_display_name)

    def image_get_record(self, index):
        return self.records[index]

    def add_image(self, slot, program="app.bin", algo="loader.bin", flags=31,
                  data=PROGRAM, chip="MM32", desc="TEST"):
        self.records[slot] = pack_record(slot, flags, sum(data), algo, program, chip, desc)
        self.files[(BIN + program).lower()] = data
        self.files[(ALG + algo).lower()] = ALGORITHM
        if flags & 2:
            dot = program.rfind(".")
            opt = program[:dot] + "_opt.bin" if 0 <= dot < 30 else "default_opt.bin"
            self.files[(BIN + opt).lower()] = OPT
        self.balances[program.lower()] = (True, 42)

    def file_size(self, path):
        data = self.files.get(path.lower())
        return len(data) if data is not None else None

    def list_dir(self, path):
        if path not in self.directories:
            raise FileNotFoundError(path)
        return []

    def mkdir(self, path):
        parent = path.rstrip("/").rsplit("/", 1)[0] + "/"
        if parent not in self.directories:
            raise FileNotFoundError(parent)
        self.directories.add(path)

    def stage_algorithm(self, name):
        # The firmware keeps the first successful BIN close across repeated
        # non-empty, unnumbered STAGE commands in the same session.
        if name and not self.staged_algorithm:
            self.import_program = None
            self.import_consumed = False
        self.staged_algorithm = name
        self.current = 255

    def get_free(self):
        return dict(free_kb=self.free_kb, total_kb=16000)

    def pull_bytes(self, remote, maximum):
        data = self.files[remote.lower()]
        if len(data) > maximum:
            raise ValueError('oversize file')
        if self.short_read == remote.lower():
            data = data[:-1]
        return data

    def push_bytes(self, remote, data, callback=None):
        self.current = 255  # Opening any file for write invalidates the live selection.
        self.written.append(remote.lower())
        self.files[remote.lower()] = data
        if self.fail_push and self.fail_push in remote:
            self.files[remote.lower()] = data[:1]
            raise OSError("simulated transfer interruption")
        if (self.staged_algorithm and not self.import_consumed and self.import_program is None
                and remote.startswith(BIN) and 0 < len(remote[len(BIN):]) <= 31):
            self.import_program = remote[len(BIN):].lower()
        if callback:
            for offset in range(0, len(data), 56):
                callback(min(offset + 56, len(data)), len(data))
        return len(data)

    def rm(self, path):
        self.current = 255
        del self.files[path.lower()]

    def get_burn_quota(self, name=None):
        if name is None:
            name = unpack_record(self.records[self.current])["bin"] if self.current < 100 else ""
        if name and self.bound_quota != name.lower():
            self.bound_quota = name.lower()
            self.quota_switches += 1
        enabled, remaining = self.balances.get(name.lower(), (True, 0))
        return dict(enabled=enabled, remaining=remaining, fault=False)

    def quota_peek(self, name):
        # The firmware catalog may still have yesterday's balance for the live file.
        enabled, remaining = self.balances.get(name.lower(), (True, 0))
        return dict(enabled=enabled, remaining=99 if self.bound_quota == name.lower()
                    else remaining, known=False)

    def set_burn_quota(self, enabled, remaining, name):
        # An ordinary named SET preserves (possibly unknown) history.
        if self.staged_algorithm and not self.import_consumed and self.import_program == name.lower():
            self.batch_stats[name.lower()] = (remaining, 0)
            self.import_consumed = True
            self.import_program = None
        self.balances[name.lower()] = (enabled, remaining)
        return self.get_burn_quota(name)

    def burn_current(self):
        name = unpack_record(self.records[self.current])["bin"].lower()
        enabled, remaining = self.balances[name]
        if enabled and not remaining:
            return False
        if enabled:
            self.balances[name] = (True, remaining - 1)
        if name in self.batch_stats:
            total, used = self.batch_stats[name]
            self.batch_stats[name] = (total, used + 1)
        return True

    def image_commit(self, previous, crc):
        self.staged_algorithm = ""
        bank = self.files[STAGE]
        stage = parse_bank(bank)
        if self.seq != previous or bank_crc(bank) != crc:
            raise RuntimeError("invalid transaction")
        self.seq, self.current = stage["seq"], stage["current"]
        self.saved, self.records, self.valid = self.current, stage["records"], True
        if self.fail_after_commit:
            self.connected = False
            raise ConnectionError("lost commit reply")
        detail = 0x84 if self.bad_apply else 0
        self.bad_apply = False
        return dict(current=self.current, new_seq=self.seq, detail=detail, bank_crc=crc)

    def image_abort(self):
        self.staged_algorithm = ""
        self.current = self.saved
        self.files.pop(STAGE, None)
        return dict(detail=0, current=self.current)


class DeviceTests(unittest.TestCase):
    def setUp(self):
        try:
            import remote_image_device
        except ModuleNotFoundError as exc:
            self.fail(f"USB selected-slot interface is missing: {exc}")
        self.usb = remote_image_device
        self.source = MemoryProbe()
        self.source.add_image(1, program="other.bin", flags=5, data=b"other")
        self.source.add_image(7)

    def test_reads_selected_slot_and_live_balance(self):
        self.source.get_burn_quota()
        prior_switches = self.source.quota_switches
        image = self.usb.export_image(self.source, 7)
        self.assertEqual((image.slot, image.program, image.algorithm, image.opt),
                         (7, PROGRAM, ALGORITHM, OPT))
        self.assertEqual((image.channel_b, image.quota_enabled, image.quota_remaining),
                         (True, True, 42))
        self.assertEqual(self.source.current, 1)
        self.assertEqual(self.source.written, [])
        self.assertEqual(self.source.quota_switches, prior_switches)
        # Also export the current slot whose archive is stale after a burn.
        self.assertEqual(self.usb.export_image(self.source, 1).quota_remaining, 42)

    def test_publisher_quota_override_does_not_open_or_modify_device_ledgers(self):
        def no_quota_io(*args):
            self.fail("发布设置覆盖时不能读取或者修改烧录器次数")
        self.source.get_burn_quota = no_quota_io
        self.source.quota_peek = no_quota_io
        self.source.set_burn_quota = no_quota_io
        for setting, expected in [((True, 3), (True, 3)), ((True, 0), (True, 0)),
                                  ((False, 15), (False, 0))]:
            with self.subTest(setting=setting):
                image = self.usb.export_image(self.source, 7, quota_setting=setting)
                self.assertEqual((image.quota_enabled, image.quota_remaining), expected)
                self.assertEqual((image.program, image.algorithm, image.opt), (PROGRAM, ALGORITHM, OPT))
                self.assertEqual(self.source.written, [])

    def test_round_trip_empty_target_preserves_legacy_fields(self):
        for chip, desc in [("", "IMAGE 000"), ("X" * 16, "Y" * 24)]:
            with self.subTest(chip=chip):
                self.source.add_image(7, program="no_suffix", flags=3, chip=chip, desc=desc)
                image = self.usb.export_image(self.source, 7)
                self.assertIsNone(image.channel_b)
                target = MemoryProbe()
                target.valid = False
                target.current = target.saved = 255
                target.seq = 0
                self.usb.preflight(target, 7, image.summary())
                self.assertEqual(target.written, [])
                self.usb.install_image(target, 7, image)
                self.assertEqual(target.current, 7)
                self.assertEqual(self.usb.export_image(target, 7), image)

    def test_round_trip_preserves_flags_and_isolates_shared_case_insensitive_names(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="APP.BIN", algo="LOADER.BIN", data=PROGRAM)
        target.files[ALG + "loader.bin"] = ALGORITHM[:-1] + b"!"
        target.balances["app.bin"] = (True, 3)
        other = self.usb.export_image(target, 1)
        other_record = target.records[1]
        installed = self.usb.install_image(target, 7, image)
        self.assertEqual(target.records[1], other_record)
        self.assertEqual(self.usb.export_image(target, 1), other)
        saved = self.usb.export_image(target, 7)
        physical = unpack_record(target.records[7])["bin"]
        self.assertNotEqual(physical.lower(), "app.bin")
        self.assertEqual((saved.program_name, installed.display_name), ("app.bin", "app.bin"))
        self.assertEqual(target.files[DOWNLOAD + physical + ".nam"], b"app.bin")
        self.assertNotIn(BIN + physical + ".nam", target.files)
        self.assertNotEqual(saved.algorithm_name.lower(), "loader.bin")
        self.assertEqual((saved.algorithm, saved.program, saved.opt, saved.channel_b,
                          saved.quota_remaining), (ALGORITHM, PROGRAM, OPT, True, 42))

    def test_prefixed_name_survives_collisions_republication_and_legacy_display(self):
        image = replace(self.usb.export_image(self.source, 7), program_name="007_Demo.bin")
        for capable in (True, False):
            with self.subTest(capable=capable):
                target = MemoryProbe()
                target.supports_display_name = capable
                target.add_image(1, program="other.bin")
                first = self.usb.install_image(target, 7, image)
                self.assertEqual(first.display_name, "Demo.bin")
                self.assertFalse(unpack_record(target.records[7])["flags"] & IMAGE_REC_DISPLAY_NAME)
                second = self.usb.install_image(target, 7, image)
                self.assertEqual(unpack_record(target.records[7])["bin"], "Demo.bin")
                self.assertEqual(second.display_name, "Demo.bin")
                self.assertEqual(self.usb.export_image(target, 7), image)
                third = self.usb.install_image(target, 7, self.usb.export_image(target, 7))
                rec = unpack_record(target.records[7])
                self.assertRegex(rec["bin"], r"^007_r[0-9a-f]{12}\.bin$")
                self.assertTrue(rec["flags"] & IMAGE_REC_DISPLAY_NAME)
                self.assertEqual(third.display_name, "Demo.bin" if capable else rec["bin"][4:])
                self.assertEqual(self.usb.export_image(target, 7), image)
                self.assertNotIn(DOWNLOAD + "demo.bin.nam", target.files)
                self.assertEqual(target.batch_stats[rec["bin"]], (42, 0))

    def test_sidecar_collision_chooses_another_candidate_and_preserves_foreign_data(self):
        image = replace(self.usb.export_image(self.source, 7), program_name="007_Demo.bin")
        target = MemoryProbe()
        target.add_image(1, program="007_demo.bin")
        target.files[DOWNLOAD + "demo.bin.nam"] = b"customer data"
        target.files[DOWNLOAD + "readme.bin.nam"] = b"manual file"
        self.usb.install_image(target, 7, image)
        first = unpack_record(target.records[7])
        self.assertRegex(first["bin"], r"^007_r")
        label = DOWNLOAD + first["bin"] + ".nam"
        self.assertEqual(target.files.get(label), b"007_Demo.bin")
        # Another slot still references this exact file set when slot 7 changes.
        target.records[9] = bytes((9,)) + target.records[7][1:]
        self.usb.install_image(target, 7, replace(image, program_name="readme.bin"))
        self.assertEqual(target.files.get(label), b"007_Demo.bin")
        self.assertEqual(target.files[DOWNLOAD + "demo.bin.nam"], b"customer data")
        self.assertEqual(target.files[DOWNLOAD + "readme.bin.nam"], b"manual file")
        self.assertEqual(self.usb.export_image(target, 9).program_name, "007_Demo.bin")

    def test_sealed_filename_bank_progress_and_replacement(self):
        from uuid import uuid4
        from note_font import NAME_DIR, build_filename
        from publisher_seal import seal_image
        from sealed_image import SealedImage

        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="keep.bin")
        bank = build_filename("demo.v1.bin", sum(image.program))

        def install(bank):
            data, receipt = seal_image(image, bytes(range(32)), uuid4())
            sealed = SealedImage.decode(data, receipt)
            updates = []
            self.usb.install_image(target, 7, sealed, sealed_info=receipt, name_bank=bank,
                                   progress=lambda sent, total: updates.append((sent, total)))
            total = sum(map(len, sealed.assets.values())) + len(image.program_name)
            self.assertTrue(updates)
            self.assertEqual(updates[-1], (total, total))
            self.assertEqual(updates, sorted(updates))
            self.assertTrue(all(0 < n <= t == total for n, t in updates))
            rec = unpack_record(target.records[7])
            self.assertEqual(target.files[BIN + rec['bin']], sealed.assets['program'])
            self.assertEqual(target.files[ALG + rec['algo']], sealed.assets['algorithm'])
            self.assertEqual(target.files[BIN + rec['bin'][:-4] + '_opt.bin'], sealed.assets['opt'])
            return NAME_DIR + rec['bin']

        previous = install(bank)
        self.assertEqual(target.files[previous], bank)
        self.assertEqual(bank[:4], b'NXFN')
        self.assertEqual(struct.unpack_from('<I', bank, 12)[0], sum(image.program))
        # A partial display write must not retire the old slot or its filename.
        target.fail_push = NAME_DIR
        with self.assertRaisesRegex(OSError, 'interruption'):
            install(bank)
        self.assertEqual([p for p in target.files if p.startswith(NAME_DIR)], [previous])
        self.assertEqual(target.current, 7)
        target.fail_push = None
        new = install(None)
        self.assertNotIn(previous, target.files)
        self.assertNotIn(new, target.files)
        self.assertEqual(target.current, 7)

    def test_partial_name_write_rolls_back_files_selection_and_history(self):
        target = MemoryProbe()
        target.add_image(7)
        target.saved = target.current = 7
        target.batch_stats["app.bin"] = (50, 8)
        image = self.usb.export_image(target, 7)
        original_files = target.files.copy()
        original_record = target.records[7]
        target.fail_push = ".nam"
        with self.assertRaisesRegex(OSError, "interruption"):
            self.usb.install_image(target, 7, image)
        self.assertEqual((target.records[7], target.current), (original_record, 7))
        self.assertEqual(target.files, original_files)
        self.assertEqual(target.batch_stats, {"app.bin": (50, 8)})

    def test_name_file_appearing_after_preflight_is_never_overwritten_or_removed(self):
        image = replace(self.usb.export_image(self.source, 7), program_name="007_Demo.bin")
        target = MemoryProbe()
        target.add_image(1, program="007_demo.bin")
        size = target.file_size
        label = DOWNLOAD + "demo.bin.nam"
        def file_size(path):
            if path == STAGE:
                target.files[label] = b"new manual file"
            return size(path)
        target.file_size = file_size
        with self.assertRaisesRegex(RuntimeError, "预检后已更改"):
            self.usb.install_image(target, 7, image)
        self.assertEqual(target.files[label], b"new manual file")
        self.assertNotIn(BIN + "demo.bin", target.files)
        self.assertEqual((target.records[7], target.current), (empty_record(7), 1))

    def test_cleanup_stops_if_another_slot_adopts_old_files_before_unlink(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="APP.BIN")
        self.usb.install_image(target, 7, image)
        old_record = target.records[7]
        name = unpack_record(old_record)["bin"]
        old_paths = {BIN + name, DOWNLOAD + name + ".nam", BIN + name[:-4] + "_opt.bin"}
        size = target.file_size
        def file_size(path):
            if path in old_paths and target.records[7] != old_record and target.current == 7:
                target.records[9] = bytes((9,)) + old_record[1:]
                target.current = target.saved = 9
                target.seq += 1
            return size(path)
        target.file_size = file_size
        with self.assertRaises(self.usb.CommittedImageError):
            self.usb.install_image(target, 7, replace(image, program=b"new batch"))
        self.assertTrue(old_paths <= target.files.keys())
        self.assertEqual(target.current, 9)
        self.assertEqual(self.usb.export_image(target, 9).program_name, "app.bin")

    def test_export_falls_back_for_absent_or_invalid_metadata_and_reports_incomplete_reads(self):
        name = "007_r0123456789ab.bin"
        self.source.add_image(7, program=name, flags=31 | IMAGE_REC_DISPLAY_NAME)
        path = DOWNLOAD + name + ".nam"
        for invalid in (None, b"", b"../a.bin", b"name\x00", b"X" * 32, b"\xff", b"PRN.bin"):
            with self.subTest(invalid=invalid):
                if invalid is not None:
                    self.source.files[path] = invalid
                self.assertEqual(self.usb.export_image(self.source, 7).program_name, name)
        self.source.files[path] = b"007_Name.bin"
        self.assertEqual(self.usb.export_image(self.source, 7).program_name, "007_Name.bin")
        self.source.short_read = path
        with self.assertRaisesRegex(RuntimeError, "读取不完整"):
            self.usb.export_image(self.source, 7)

    def test_reuses_identical_algorithm_and_checks_space_for_staging(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="other.bin")
        target.free_kb = 0
        with self.assertRaises(RuntimeError):
            self.usb.preflight(target, 7, image.summary())
        target.free_kb = 8000
        self.usb.install_image(target, 7, image)
        self.assertNotIn(ALG + "loader.bin", target.written)
        self.assertEqual(unpack_record(target.records[7])["algo"], "loader.bin")

    def test_unreadable_record_or_file_aborts_without_writes(self):
        self.source.short_read = BIN + "app.bin"
        with self.assertRaises(RuntimeError):
            self.usb.export_image(self.source, 7)
        self.source.short_read = None
        self.source.files[BIN + "app.bin"] = b"bad"
        with self.assertRaisesRegex(RuntimeError, "SUM32"):
            self.usb.export_image(self.source, 7)
        with self.assertRaises(RuntimeError):
            self.usb.export_image(self.source, 8)
        self.source.files[BIN + "app.bin"] = PROGRAM
        image = self.usb.export_image(self.source, 7)
        self.source.records[80] = b""
        with self.assertRaises(RuntimeError):
            self.usb.preflight(self.source, 7, image.summary())
        self.assertEqual(self.source.written, [])

    def test_rejects_wrong_slot_and_disconnected_target(self):
        image = self.usb.export_image(self.source, 7)
        with self.assertRaises(ValueError):
            self.usb.preflight(self.source, 8, image.summary())
        with self.assertRaises(ValueError):
            self.usb.install_image(self.source, 8, image)
        self.source.connected = False
        with self.assertRaises(ConnectionError):
            self.usb.install_image(self.source, 7, image)
        self.assertEqual(self.source.written, [])

    def test_interrupted_replace_preserves_old_files_record_and_balance(self):
        image = self.usb.export_image(self.source, 7)
        for failure in ("during_upload", "apply_failed"):
            with self.subTest(failure=failure):
                target = MemoryProbe()
                target.add_image(7, data=b"OLD")
                target.saved = target.current = 7
                target.balances["app.bin"] = (True, 1)
                old_image = self.usb.export_image(target, 7)
                old_record = target.records[7]
                if failure == "during_upload":
                    target.fail_push = STAGE
                else:
                    target.bad_apply = True
                with self.assertRaises((RuntimeError, OSError)):
                    self.usb.install_image(target, 7, image)
                self.assertEqual(target.records[7], old_record)
                self.assertEqual(target.current, 7)
                self.assertEqual(self.usb.export_image(target, 7), old_image)

    def test_failed_replacement_restores_previous_slot_note(self):
        for before, after in ((b'NXNFbefore', b'NXNFafter'), (None, b'NXNFcreated'),
                              (b'NXNFdeleted', None)):
            with self.subTest(before=before, after=after):
                target = MemoryProbe()
                target.add_image(7)
                target.saved = target.current = 7
                path = DOWNLOAD + 'note/007.bin'
                if before is not None:
                    target.files[path] = before
                image = replace(self.usb.export_image(self.source, 7), note=after)
                def reject_quota(*_):
                    self.assertEqual(target.files.get(path), after)
                    raise RuntimeError('quota rejected')
                target.set_burn_quota = reject_quota
                with self.assertRaisesRegex(RuntimeError, 'quota rejected'):
                    self.usb.install_image(target, 7, image)
                self.assertEqual(target.files.get(path), before)
                self.assertEqual(target.current, 7)

    def test_lost_commit_reply_keeps_committed_assets(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="other.bin")
        target.fail_after_commit = True
        with self.assertRaises((ConnectionError, RuntimeError)):
            self.usb.install_image(target, 7, image)
        target.connected = True
        self.assertEqual(self.usb.export_image(target, 7), image)

    def test_pull_initializes_known_total_and_used_even_with_a_stale_import_token(self):
        image = self.usb.export_image(self.source, 7)
        for enabled, count, can_burn in [(True, 100, True), (True, 0, False), (False, 0, True)]:
            with self.subTest(enabled=enabled, count=count):
                target = MemoryProbe()
                target.add_image(1, program="other.bin")
                target.batch_stats["other.bin"] = (49, 7)
                target.staged_algorithm = "old.bin"
                target.import_program = "interrupted.bin"
                self.usb.install_image(target, 7, replace(image, quota_enabled=enabled, quota_remaining=count))
                name = unpack_record(target.records[7])["bin"].lower()
                self.assertEqual(target.batch_stats.get(name), (count, 0))
                self.assertEqual(target.balances[name], (enabled, count))
                self.assertEqual(target.burn_current(), can_burn)
                self.assertEqual(target.batch_stats[name], (count, int(can_burn)))
                self.assertEqual(target.balances[name], (enabled, 99 if enabled and can_burn else 0))
                self.assertEqual(target.batch_stats["other.bin"], (49, 7))

    def test_identical_image_and_balance_start_new_batch_without_resetting_old_live_history(self):
        image = replace(self.usb.export_image(self.source, 7), quota_remaining=100)
        for interrupt in (True, False):
            with self.subTest(interrupt=interrupt):
                target = MemoryProbe()
                target.add_image(7)
                target.current = target.saved = 7
                target.balances["app.bin"] = (True, 100)
                target.batch_stats["app.bin"] = (108, 8)
                previous_record = target.records[7]
                if interrupt:
                    target.fail_push = STAGE  # SET has already completed for the new file.
                    with self.assertRaises(OSError):
                        self.usb.install_image(target, 7, image)
                    self.assertEqual(target.records[7], previous_record)
                else:
                    self.usb.install_image(target, 7, image)
                    name = unpack_record(target.records[7])["bin"].lower()
                    self.assertNotEqual(name, "app.bin")
                    self.assertEqual(target.batch_stats.get(name), (100, 0))
                self.assertEqual(target.batch_stats["app.bin"], (108, 8))
                self.assertEqual(target.balances["app.bin"], (True, 100))

    def test_corrupt_upload_and_malformed_table_never_become_live(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="other.bin")
        old = target.records.copy()
        target.short_read = BIN + "app.bin"
        with self.assertRaises(RuntimeError):
            self.usb.install_image(target, 7, image)
        self.assertEqual((target.records, target.current), (old, 1))
        target.short_read = None
        target.valid = False  # A no-bank response cannot have a current slot or seq.
        with self.assertRaises(RuntimeError):
            self.usb.preflight(target, 7, image.summary())

    def test_interleaved_commit_never_rolls_back_another_concurrent_edit(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="other.bin")
        commit = target.image_commit

        def competing_commit(seq, crc):
            result = commit(seq, crc)
            if target.records[2] == empty_record(2):
                target.add_image(2, program="elsewhere.bin", data=b"independent edit")
                raise RuntimeError("competing transaction")
            return result

        target.image_commit = competing_commit
        with self.assertRaises(RuntimeError):
            self.usb.install_image(target, 7, image)
        self.assertEqual(unpack_record(target.records[2])["bin"], "elsewhere.bin")
        self.assertEqual(self.usb.export_image(target, 7), image)

    def test_replaced_private_assets_are_reclaimed_and_final_slot_applied(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="APP.BIN")
        self.usb.install_image(target, 7, image)
        old = unpack_record(target.records[7])["bin"]
        old_opt = old.rsplit(".", 1)[0] + "_opt.bin"
        next_image = replace(image, channel_b=False, program=b"replacement", opt=None)
        self.usb.install_image(target, 7, next_image)
        self.assertNotIn(BIN + old.lower(), target.files)
        self.assertNotIn(BIN + old_opt.lower(), target.files)
        self.assertNotIn(DOWNLOAD + old.lower() + ".nam", target.files)
        self.assertEqual(target.current, 7)
        saved = self.usb.export_image(target, 7)
        self.assertIs(saved.channel_b, False)
        self.assertIsNone(saved.opt)
        self.assertEqual(saved.program, b"replacement")

    def test_manual_program_and_quota_survive_commit_failure_success_and_retry(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="other.bin")
        target.files[BIN + "app.bin"] = PROGRAM
        target.files[BIN + "app_opt.bin"] = OPT
        target.balances["app.bin"] = (True, 1)
        target.fail_push = STAGE
        with self.assertRaises(OSError):
            self.usb.install_image(target, 7, image)
        self.assertEqual(target.balances["app.bin"], (True, 1))
        self.assertEqual(target.files[BIN + "app_opt.bin"], OPT)
        target.fail_push = None
        self.usb.install_image(target, 7, image)
        saved = self.usb.export_image(target, 7)
        self.assertNotEqual(unpack_record(target.records[7])["bin"].lower(), "app.bin")
        self.assertEqual(saved.program_name, "app.bin")
        self.assertEqual(saved.quota_remaining, 42)
        self.usb.install_image(target, 7, image)
        repeated = self.usb.export_image(target, 7)
        self.assertEqual(repeated, saved)
        self.assertEqual(target.balances["app.bin"], (True, 1))
        self.assertEqual(target.files[BIN + "app.bin"], PROGRAM)

    def test_file_appearing_after_planning_is_never_truncated_or_removed(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="other.bin")
        size = target.file_size
        def file_size(path):
            if path == STAGE:
                target.files[BIN + "app.bin"] = b"appeared during planning"
            return size(path)
        target.file_size = file_size
        with self.assertRaises(RuntimeError):
            self.usb.install_image(target, 7, image)
        self.assertEqual(target.files[BIN + "app.bin"], b"appeared during planning")
        self.assertEqual(target.written, [])

    def test_old_record_with_hash_shaped_filenames_does_not_prove_ownership(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="other.bin")
        target.add_image(7, program="007_r123456abcdef.bin", algo="rimg-a-123456abcdef.bin")
        private_looking = {path: data for path, data in target.files.items()
                           if "123456abcdef" in path}
        self.usb.install_image(target, 7, image)
        for path, data in private_looking.items():
            self.assertEqual(target.files.get(path), data)

    def test_preflight_restores_missing_download_tree_before_claim(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.directories = {"0:/"}
        target.valid = False
        target.saved = target.current = 255
        target.seq = 0
        self.usb.preflight(target, 7, image.summary())
        self.assertEqual(target.directories, {"0:/", "0:/download/", BIN, ALG})
        self.assertEqual(target.current, 255)
        self.assertEqual(target.written, [])
        self.usb.install_image(target, 7, image)
        self.assertEqual(self.usb.export_image(target, 7), image)

    def test_directory_creation_failure_preserves_current_selection_and_data(self):
        image = self.usb.export_image(self.source, 7)
        self.source.directories.remove(BIN)
        def fail(path):
            raise RuntimeError("mkdir rejected")
        self.source.mkdir = fail
        with self.assertRaisesRegex(RuntimeError, "mkdir rejected"):
            self.usb.preflight(self.source, 7, image.summary())
        self.assertEqual((self.source.current, self.source.written), (1, []))

    def test_manual_selection_is_not_rearmed_to_old_bank_on_failure(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="previous.bin")
        target.saved, target.current = 1, 255
        target.fail_push = STAGE
        with self.assertRaisesRegex(RuntimeError, "重新选择"):
            self.usb.install_image(target, 7, image)
        self.assertEqual(target.current, 255)
        self.assertEqual(target.records[7], empty_record(7))

    def test_cleanup_failure_reports_committed_result_according_to_final_selection(self):
        image = self.usb.export_image(self.source, 7)
        for can_reapply in (True, False):
            with self.subTest(can_reapply=can_reapply):
                target = MemoryProbe()
                target.add_image(1, program="APP.BIN")
                self.usb.install_image(target, 7, image)
                def failed_unlink(path):
                    target.current = 255  # The firmware invalidates before unlink.
                    raise RuntimeError("unlink failed")
                target.rm = failed_unlink
                updated = replace(image, program=b"new")
                if can_reapply:
                    installed = self.usb.install_image(target, 7, updated)
                    self.assertIn("清理", installed.warning)
                    self.assertEqual(installed.display_name, "app.bin")
                    self.assertEqual(self.usb.export_image(target, 7).program, b"new")
                    self.assertEqual(target.current, 7)
                else:
                    target.image_abort = lambda: dict(detail=3, current=255)
                    with self.assertRaisesRegex(self.usb.CommittedImageError, "镜像已写入"):
                        self.usb.install_image(target, 7, updated)


if __name__ == "__main__":
    unittest.main()
