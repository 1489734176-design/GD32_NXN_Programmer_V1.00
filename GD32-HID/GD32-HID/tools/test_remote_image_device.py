"""Selected image transfers against an in-memory model of the USB/FatFs device."""
import struct
import unittest
from dataclasses import replace
from pathlib import Path

from image_tool import bank_crc, empty_record, pack_record, parse_bank, unpack_record


ALG = "0:/download/firmware/"
BIN = "0:/download/bin/"
STAGE = "0:/download/stg.dat"
ALGORITHM = struct.pack("<17I", *([0] * 13 + [16, 1, 0x1FFFF800, 8])) + bytes(range(16))
PROGRAM = b"\x01\x03\x07"
OPT = b"\x7f\x80"


class MemoryProbe:
    def __init__(self):
        self.records = [empty_record(i) for i in range(100)]
        self.files = {}
        self.balances = {}
        self.connected = True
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

    def image_info(self):
        return dict(version=1, slots=100, current=self.current, seq=self.seq,
                    flags=int(self.valid))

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
        if name != "":
            raise AssertionError("expected selection cancellation")
        self.current = 255

    def get_free(self):
        return dict(free_kb=self.free_kb, total_kb=16000)

    def pull(self, remote, local, callback=None):
        data = self.files[remote.lower()]
        if self.short_read == remote.lower():
            data = data[:-1]
        Path(local).write_bytes(data)
        return len(data)

    def push(self, local, remote, callback=None):
        self.current = 255  # Opening any file for write invalidates the live selection.
        self.written.append(remote.lower())
        data = Path(local).read_bytes()
        self.files[remote.lower()] = data
        if self.fail_push and self.fail_push in remote:
            self.files[remote.lower()] = data[:1]
            raise OSError("simulated transfer interruption")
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
        self.balances[name.lower()] = (enabled, remaining)
        return self.get_burn_quota(name)

    def image_commit(self, previous, crc):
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
        self.usb.install_image(target, 7, image)
        self.assertEqual(target.records[1], other_record)
        self.assertEqual(self.usb.export_image(target, 1), other)
        saved = self.usb.export_image(target, 7)
        self.assertNotEqual(saved.program_name.lower(), "app.bin")
        self.assertNotEqual(saved.algorithm_name.lower(), "loader.bin")
        self.assertEqual((saved.algorithm, saved.program, saved.opt, saved.channel_b,
                          saved.quota_remaining), (ALGORITHM, PROGRAM, OPT, True, 42))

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

    def test_lost_commit_reply_keeps_committed_assets(self):
        image = self.usb.export_image(self.source, 7)
        target = MemoryProbe()
        target.add_image(1, program="other.bin")
        target.fail_after_commit = True
        with self.assertRaises((ConnectionError, RuntimeError)):
            self.usb.install_image(target, 7, image)
        target.connected = True
        self.assertEqual(self.usb.export_image(target, 7), image)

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
        self.assertNotEqual(saved.program_name.lower(), "app.bin")
        self.assertEqual(saved.quota_remaining, 42)
        self.usb.install_image(target, 7, image)
        self.assertEqual(self.usb.export_image(target, 7), saved)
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
                    warning = self.usb.install_image(target, 7, updated)
                    self.assertIn("清理", warning)
                    self.assertEqual(self.usb.export_image(target, 7).program, b"new")
                    self.assertEqual(target.current, 7)
                else:
                    target.image_abort = lambda: dict(detail=3, current=255)
                    with self.assertRaisesRegex(self.usb.CommittedImageError, "镜像已写入"):
                        self.usb.install_image(target, 7, updated)


if __name__ == "__main__":
    unittest.main()
