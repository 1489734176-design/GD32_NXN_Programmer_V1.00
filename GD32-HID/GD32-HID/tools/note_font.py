#!/usr/bin/env python3
"""Build the 16x16 Chinese note bank used by the offline programmer.

Glyphs use the same method as the existing ui_chinese_font.h table:
SimSun (simsun.ttc) at 16 px, drawn at (0,0) into a 1-bit 16x16 image.
Pillow's 1-bit tobytes() is row-major, 2 bytes per row, MSB left - exactly
the layout LCD_BlitMonoColor() reads with column_pages = 0.

Usage:
    python note_font.py "正在烧录 0230 测试固件"           # write a .bin here
    python note_font.py "备注文字" -o note.bin
    python note_font.py "备注文字" --push 0                # upload slot 000
"""
import argparse
import struct
import sys
import zlib
from pathlib import Path

NOTE_MAGIC = b"NXNF"
BANK_VERSION = 1
NOTE_MAX_GBK = 64          # 32 个汉字，LCD 每行 15 字，共两行
NOTE_TEXT_MAX = NOTE_MAX_GBK + 2  # NUL 和对齐字节
NOTE_GLYPH_MAX = 32
NOTE_SIZE = 12 + NOTE_TEXT_MAX + NOTE_GLYPH_MAX * 34 + 4
# Name banks add the program SUM32; text fits the main screen's 19 + 28 cells.
NAME_MAGIC = b"NXFN"
NAME_TEXT_MAX = 48         # GBK bytes, NUL included
NAME_GLYPH_MAX = 24
NAME_SIZE = 16 + NAME_TEXT_MAX + NAME_GLYPH_MAX * 34 + 4
NAME_DIR = "0:/download/name/"
DEFAULT_FONT = "C:/Windows/Fonts/simsun.ttc"
LCD_LINE_WIDTH = 240        # visible width of the note line


def _font(path):
    try:
        from PIL import ImageFont
    except ImportError as exc:
        raise RuntimeError("需要 Pillow：pip install pillow") from exc
    try:
        return ImageFont.truetype(str(path), 16)
    except OSError as exc:
        raise RuntimeError(f"找不到字体：{path}") from exc


def _glyph(ch, font):
    from PIL import Image, ImageDraw
    image = Image.new("1", (16, 16))
    ImageDraw.Draw(image).text((0, 0), ch, font=font, fill=1)
    # 1-bit bitmap: 16 rows x 2 bytes, MSB left - the ui_chinese_font.h layout.
    return image.tobytes()


def encode_text(text):
    """Return (gbk bytes, [(code, char)] in first-seen order, pixel width)."""
    raw = bytearray()
    glyphs = []
    width = 0
    for ch in text:
        try:
            part = ch.encode("gbk")
        except UnicodeEncodeError as exc:
            raise ValueError(f"字符 {ch!r} 不在 GBK 字符集中") from exc
        if len(part) == 1:
            if not 0x20 <= part[0] <= 0x7E:
                raise ValueError(f"字符 {ch!r} 不是可显示的 ASCII")
            width += 8
        elif len(part) == 2:
            code = (part[0] << 8) | part[1]
            if all(code != c for c, _ in glyphs):
                glyphs.append((code, ch))
            width += 16
        else:
            raise ValueError(f"字符 {ch!r} 无法用于 16x16 字模")
        raw += part
    return bytes(raw), glyphs, width


def build_note(text, font_path=DEFAULT_FONT):
    """Return the note bank bytes and a short summary for the caller."""
    raw, glyphs, width = encode_text(text)
    if not raw:
        raise ValueError("备注不能为空")
    if len(raw) > NOTE_MAX_GBK:
        raise ValueError(f"烧录说明最多 {NOTE_MAX_GBK} 字节（32 个汉字或等宽字符）")
    # 短说明保留原格式，可由旧固件直接读取。长说明使用 NXNF v2。
    if len(raw) <= 33:
        bank = _pack_bank(NOTE_MAGIC, raw, glyphs, 34, 16, font_path)
    else:
        bank = _pack_bank(NOTE_MAGIC, raw, glyphs, NOTE_TEXT_MAX, NOTE_GLYPH_MAX, font_path, version=2)
    return bank, len(raw), len(glyphs), width


def build_filename(name, checksum, font_path=DEFAULT_FONT):
    """Build an NXFN bank for the target program name, not its FatFs path."""
    name = "".join(ch if ch >= " " and ch != "\x7f" else "?" for ch in name)
    # Unsupported characters must not prevent injection. Drop an incomplete GBK
    # pair at the end when the name is longer than the two display rows.
    name = name.encode("gbk", errors="replace")[:NAME_TEXT_MAX - 1].decode("gbk", errors="ignore")
    raw, glyphs, _ = encode_text(name)
    return _pack_bank(NAME_MAGIC, raw, glyphs, NAME_TEXT_MAX, NAME_GLYPH_MAX, font_path,
                      extra_header=struct.pack("<I", checksum))


def _pack_bank(magic, raw, glyphs, text_max, glyph_max, font_path, extra_header=b"", *, version=BANK_VERSION):
    glyphs = sorted(glyphs)
    header = struct.pack("<4sHHB3x", magic, version, len(raw), len(glyphs)) + extra_header
    codes = b"".join(struct.pack("<H", code) for code, _ in glyphs)
    bitmap = b""
    if glyphs:
        font = _font(font_path)
        bitmap = b"".join(_glyph(ch, font) for _, ch in glyphs)
    body = (header + raw.ljust(text_max, b"\0") + codes.ljust(glyph_max * 2, b"\0")
            + bitmap.ljust(glyph_max * 32, b"\0"))
    return body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)


def note_path(slot):
    return f"0:/download/note/{slot:03d}.bin"


def ascii_fallback(text, limit=23):
    """Record/summary description: keep printable ASCII, never empty if text."""
    raw = "".join(ch for ch in text if 0x20 <= ord(ch) <= 0x7E).strip()
    if raw:
        return raw[:limit]
    return "CN NOTE" if text.strip() else ""


def push_note(device, slot, bank):
    try:
        device.mkdir("0:/download/note/")
    except Exception:
        pass
    path = note_path(slot)
    sent = device.push_bytes(path, bank)
    if sent != len(bank):
        raise RuntimeError(f"备注写入不完整：{sent}/{len(bank)} B")
    return path


def main():
    parser = argparse.ArgumentParser(description="生成烧录说明的 16x16 中文字模包")
    parser.add_argument("text", help="备注文字（UTF-8，最多 32 个汉字或等宽字符）")
    parser.add_argument("-o", "--output", help="输出文件，默认 note.bin")
    parser.add_argument("--font", default=DEFAULT_FONT, help="16px 字体文件")
    parser.add_argument("--push", type=int, metavar="SLOT",
                        help="生成后推送到烧录器的 0:/download/note/<SLOT>.bin")
    args = parser.parse_args()
    try:
        bank, text_len, count, width = build_note(args.text, args.font)
    except (ValueError, RuntimeError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    out = Path(args.output or "note.bin")
    out.write_bytes(bank)
    print(f"备注：{text_len} 字节，{count} 个不同汉字，显示宽度 {width}px"
          f"{'（仅显示前两行，其余保留）' if width > 2 * LCD_LINE_WIDTH else ''}")
    print(f"已生成 {out}（{len(bank)} 字节）")
    if args.push is not None:
        from probe_device import DAPLinkDevice
        device = DAPLinkDevice()
        device.ensure_connection()
        path = push_note(device, args.push, bank)
        print(f"已推送到 {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
