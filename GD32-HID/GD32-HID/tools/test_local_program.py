"""纯本地程序快照与配套算法打包，无需烧录器。"""
import hashlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

from intelhex import IntelHex

from image_tool import IMAGE_FW_MAX
from local_program import LoadedProgram
from opt_config import OptConfig


class LocalProgramTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write_hex(self, filename, contents):
        ih = IntelHex()
        for address, byte in contents.items():
            ih[address] = byte
        path = self.directory / filename
        ih.write_hex_file(str(path))
        return path

    def test_bin_is_an_immutable_snapshot_and_preserves_other_operator_files(self):
        source = self.directory / "控制 Demo.BIN"
        sibling = self.directory / "Demo.bin"
        source.write_bytes(b"release A")
        sibling.write_bytes(b"other release")
        loaded = LoadedProgram.from_file(source)
        self.assertEqual((loaded.name, loaded.data), ("Demo.bin", b"release A"))
        self.assertEqual(loaded.display_name, "控制 Demo.bin")
        self.assertEqual(source.read_bytes(), b"release A")
        self.assertEqual(sibling.read_bytes(), b"other release")
        source.write_bytes(b"release B")
        self.assertEqual(loaded.data, b"release A")
        with self.assertRaises(FrozenInstanceError):
            loaded.name = "b.bin"

    def test_hex_expands_first_to_last_address_without_writing_any_bin(self):
        path = self.write_hex("程序.hex", {0x08004000: 0x10, 0x08004003: 0x20})
        original_hex = path.read_bytes()
        existing_bin = self.directory / "firmware.bin"
        existing_bin.write_bytes(b"operator copy")
        loaded = LoadedProgram.from_file(path, max_size=4)
        self.assertEqual((loaded.name, loaded.data), ("firmware.bin", b"\x10\xff\xff\x20"))
        self.assertEqual(loaded.display_name, "程序.bin")
        self.assertEqual(path.read_bytes(), original_hex)
        self.assertEqual(existing_bin.read_bytes(), b"operator copy")
        self.assertCountEqual(self.directory.iterdir(), [path, existing_bin])

    def test_hex_requires_exactly_one_valid_terminal_eof(self):
        path = self.directory / "terminal.hex"
        record = b":0100000034CB\n"
        eof = b":00000001FF\n"
        for tail in (b"", b"\n", eof + record, eof + eof, eof + b"trailing text",
                     b":00000101FE\n", b":00000001FE\n"):
            with self.subTest(tail=tail):
                path.write_bytes(record + tail)
                with self.assertRaises(ValueError):
                    LoadedProgram.from_file(path)

    def test_hex_accepts_mixed_case_eof_and_trailing_blank_lines(self):
        path = self.directory / "case.hex"
        path.write_bytes(b":0100000034cB\r\n:00000001fF\r\n\r\n \t\r\n")
        self.assertEqual(LoadedProgram.from_file(path).data, b"\x34")

    def test_long_names_stay_available_to_slot_naming_and_reserved_names_are_safe(self):
        long_stem = "." * 27 + "release_A_rev_5"
        source = self.directory / (long_stem + ".bin")
        source.write_bytes(b"abc")
        loaded = LoadedProgram.from_file(source, max_size=IMAGE_FW_MAX)
        self.assertEqual(loaded.name, source.name)
        image = loaded.as_remote_image(2, "MM32G0001A", "", False, False, 0, None)
        self.assertEqual(image.program_name, "002_release_A_rev_5.bin")
        reserved = self.directory / "CON测试.hex"
        self.write_hex(reserved.name, {0: 2})
        self.assertEqual(LoadedProgram.from_file(reserved).name, "firmware.bin")

    def test_slot_and_ordinary_limits_are_distinct_and_checked_before_hex_expansion(self):
        path = self.write_hex("large.hex", {0x08004000: 1, 0x08004000 + IMAGE_FW_MAX: 2})
        binary = self.directory / "large.bin"
        binary.write_bytes(b"x" * (IMAGE_FW_MAX + 1))
        for file in (path, binary):
            with self.subTest(file=file.suffix):
                with patch.object(IntelHex, "tobinstr", side_effect=AssertionError("expanded")):
                    with self.assertRaises(ValueError):
                        LoadedProgram.from_file(file, max_size=IMAGE_FW_MAX)
                self.assertEqual(len(LoadedProgram.from_file(file).data), IMAGE_FW_MAX + 1)
        huge = self.write_hex("sparse.hex", {0: 1, 0xFFFFFFFF: 2})
        with patch.object(IntelHex, "tobinstr", side_effect=AssertionError("expanded")):
            with self.assertRaises(ValueError):
                LoadedProgram.from_file(huge)

    def test_missing_empty_invalid_and_unsupported_inputs(self):
        for name, payload in (("empty.bin", b""), ("empty.hex", b":00000001FF\n"),
                              ("broken.hex", b":01000000ff00\n:garbage\n"), ("image.txt", b"abc")):
            with self.subTest(name=name):
                path = self.directory / name
                path.write_bytes(payload)
                with self.assertRaises(ValueError):
                    LoadedProgram.from_file(path)
        with self.assertRaises(OSError):
            LoadedProgram.from_file(self.directory / "missing.bin")

    def test_003_uses_the_legacy_0230_opt_config(self):
        config = OptConfig()
        self.assertIn("NX32F003TS", config.get_chip_models())
        self.assertIsNotNone(config.get_chip("MM32SPIN0230"))
        self.assertIs(config.get_chip("NX32F003TS"), config.get_chip("MM32SPIN0230"))
        self.assertEqual(config.get_algorithm("NX32F003TS"), config.get_algorithm("MM32SPIN0230"))

    def test_packages_exact_algorithm_options_and_settings_for_each_internal_model(self):
        loaded = LoadedProgram("board rev-3.bin", b"\x01\x20\xff")
        options = b"\xa5\x5a\x77\x88"
        spin_digest = "b64983398d8b2be78aef7254c7d9989b6eb810d399b266b3505d4414dd586160"
        for model, filename, digest in (
                ("MM32G0001A", "MM32G001-OPT_ext.bin",
                 "e57044eef0df86f37b894929260e94e0b990f1f0ff8e9664b11da109a3201012"),
                ("MM32SPIN0230", "MM32SPIN0230-OPT_ext.bin", spin_digest),
                ("NX32F003TS", "MM32SPIN0230-OPT_ext.bin", spin_digest)):
            with self.subTest(model=model):
                image = loaded.as_remote_image(7, model, "line A", True, True, 99, options)
                self.assertEqual((image.slot, image.chip, image.desc, image.channel_b), (7, model, "line A", True))
                self.assertEqual((image.program_name, image.program, image.opt), ("007_board_rev-3.bin", loaded.data, options))
                self.assertEqual((image.algorithm_name, hashlib.sha256(image.algorithm).hexdigest()), (filename, digest))
                self.assertEqual((image.quota_enabled, image.quota_remaining), (True, 99))
        for enabled, count in ((False, 13), (True, 0)):
            image = loaded.as_remote_image(99, "MM32G0001A", "", False, enabled, count, None)
            self.assertEqual((image.channel_b, image.quota_enabled, image.quota_remaining, image.opt), (False, enabled, 0, None))
        for unknown in ("NX32F001T", "mm32g0001a", ""):
            with self.subTest(chip=unknown), self.assertRaises(ValueError):
                loaded.as_remote_image(0, unknown, "", False, False, 0, None)

    def test_moving_tools_keeps_packaging_available(self):
        tools = Path(__file__).resolve().parent
        moved = self.directory / "tools"
        moved.mkdir()
        for name in ("local_program.py", "opt_config.py", "image_tool.py", "remote_image.py"):
            shutil.copyfile(tools / name, moved / name)
        shutil.copytree(tools / "algorithms", moved / "algorithms")
        script = ("import sys; sys.path.insert(0,sys.argv[1]); "
                  "from local_program import LoadedProgram; "
                  "p=LoadedProgram('a.bin',b'abc'); "
                  "assert p.as_remote_image(0,'MM32G0001A','',False,False,0,None).program==b'abc'; "
                  "assert not any(n.startswith(('PyQt5','usb.','remote_image_client')) for n in sys.modules)")
        subprocess.run([sys.executable, "-I", "-c", script, str(moved)],
                       cwd=self.directory, check=True, capture_output=True)


if __name__ == "__main__":
    unittest.main()
