#!/usr/bin/env python3
"""Note bank generator: layout, glyph compatibility and Server round-trip."""
import base64
import re
import struct
import sys
import unittest
import zlib
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
FONT_HEADER = ROOT / "USER/BSP/ui_chinese_font.h"
sys.path.insert(0, str(TOOLS))

import note_font  # noqa: E402


def _pillow():
    try:
        import PIL  # noqa: F401
    except ImportError:
        return False
    return True


class NoteBankTests(unittest.TestCase):
    def test_layout_and_crc(self):
        bank, text_len, count, width = note_font.build_note("通道")
        self.assertEqual(len(bank), 594)
        self.assertEqual((text_len, count, width), (4, 2, 32))
        self.assertEqual(bank[:4], b"NXNF")
        version, length, glyphs = struct.unpack_from("<HHB", bank, 4)
        self.assertEqual((version, length, glyphs), (1, 4, 2))
        self.assertEqual(bank[12:12 + length], "通道".encode("gbk"))
        self.assertEqual(struct.unpack_from("<I", bank, 590)[0], zlib.crc32(bank[:590]) & 0xFFFFFFFF)

    @unittest.skipUnless(_pillow(), "Pillow 未安装")
    def test_glyph_matches_existing_ui_font(self):
        """The note generator must use the same SimSun 16x16 bitmaps."""
        header = FONT_HEADER.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"\{0xCDA8, \{([^}]*)\}\}", header)
        self.assertIsNotNone(match, "ui_chinese_font.h 缺少 通")
        expected = bytes(int(x, 16) for x in re.findall(r"0x([0-9A-Fa-f]{2})", match.group(1)))
        bank, _, count, _ = note_font.build_note("通")
        self.assertEqual(count, 1)
        self.assertEqual(struct.unpack_from("<H", bank, 46)[0], 0xCDA8)
        self.assertEqual(bank[78:110], expected)

    def test_filename_bank_layout_and_gbk_limit(self):
        name = "复位控制A😀固件.bin"
        bank = note_font.build_filename(name, 0x1234ABCD)
        raw = "复位控制A?固件.bin".encode("gbk")
        self.assertEqual((len(bank), note_font.NAME_SIZE), (884, 884))
        self.assertEqual(struct.unpack_from("<4sHHB3xI", bank), (b"NXFN", 1, len(raw), 6, 0x1234ABCD))
        self.assertEqual(bank[16:16 + len(raw) + 1], raw + b"\0")
        self.assertEqual(struct.unpack_from("<I", bank, 880)[0], zlib.crc32(bank[:880]))
        # 46 ASCII bytes leave one byte, not enough for the two-byte GBK code.
        capped = note_font.build_filename("A" * 46 + "测.bin", 0)
        self.assertEqual(capped[16:64], b"A" * 46 + b"\0\0")

    def test_ascii_fallback(self):
        self.assertEqual(note_font.ascii_fallback("正在烧录 0230 测试"), "0230")
        self.assertEqual(note_font.ascii_fallback("中文"), "CN NOTE")
        self.assertEqual(note_font.ascii_fallback(""), "")
        self.assertEqual(len(note_font.ascii_fallback("A" * 40)), 23)

    def test_rejects_unsupported_text(self):
        with self.assertRaises(ValueError):
            note_font.build_note("")
        with self.assertRaises(ValueError):
            note_font.build_note("😀")
        with self.assertRaises(ValueError):
            note_font.build_note("汉" * 33)
        with self.assertRaises(ValueError):
            note_font.build_note("汉" * 32 + "1")

    def test_long_note_layout_and_capacity(self):
        import remote_image
        text = "".join(chr(i) for i in range(0x4e00, 0x4e20))
        bank, length, glyphs, width = note_font.build_note(text)
        self.assertEqual((len(bank), length, glyphs, width), (1170, 64, 32, 512))
        self.assertEqual(len(bank), remote_image.NOTE_MAX_BYTES)
        self.assertEqual(struct.unpack_from("<4sHHB", bank), (b"NXNF", 2, 64, 32))
        self.assertEqual(bank[12:78], text.encode("gbk") + b"\0\0")
        self.assertEqual(struct.unpack_from("<I", bank, 1166)[0], zlib.crc32(bank[:-4]))
        self.assertEqual(len(note_font.build_note("汉" * 16 + "A")[0]), 594)
        self.assertEqual(len(note_font.build_note("汉" * 17)[0]), 1170)
        self.assertEqual(note_font.build_note("A" * 64)[1:3], (64, 0))

    def test_summary_round_trip(self):
        import local_program
        import remote_image
        bank, _, _, _ = note_font.build_note("正在烧录" * 8)
        image = local_program.LoadedProgram("t.bin", b"\x00" * 64).as_remote_image(
            3, "MM32SPIN0230", note_font.ascii_fallback("正在烧录 0230 测试"),
            True, True, 9, None, note=bank)
        summary = image.summary()
        self.assertEqual(summary["note"], base64.b64encode(bank).decode("ascii"))
        remote_image.validate_summary(summary)
        self.assertEqual(remote_image.note_payload(summary["note"]), bank)
        import uuid
        from publisher_seal import seal_image
        from remote_image_server import _PUBLIC_SUMMARY_FIELDS, _ACCEPTED_SUMMARY_FIELDS
        _, sealed_summary = seal_image(image, bytes(range(32)), uuid.uuid4())
        self.assertTrue(_PUBLIC_SUMMARY_FIELDS <= sealed_summary.keys() <= _ACCEPTED_SUMMARY_FIELDS)
        self.assertEqual(remote_image.note_payload(sealed_summary["note"]), bank)
        self.assertNotIn("note", local_program.LoadedProgram("t.bin", b"\x00" * 64).as_remote_image(
            3, "MM32SPIN0230", "", True, True, 9, None).summary())


if __name__ == "__main__":
    unittest.main()
