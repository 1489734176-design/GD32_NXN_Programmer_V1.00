"""Check the USB upgrade command against independent synthetic fixtures."""
from binascii import crc32
from hashlib import sha256
import hmac
import os
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from publisher_secret import pair_bootloader, read_paired_bootloader


TOOL = Path(__file__).with_name("usb_upgrade.py")
FLEET_MARKER = b"NXBL-FLEET-v1\0"
UPDATE_MARKER = b"NXBL-USB-UPD1\0"
BOOT_TEMPLATE = bytes.fromhex("00c0002009010008") + FLEET_MARKER + UPDATE_MARKER
UPDATE_SLOT = 0xBF40
FLEET_SLOT = 0xBF80
APP_START = 0x0800C000


class UsbUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.template = self.directory / "bootloader build.bin"
        self.template.write_bytes(BOOT_TEMPLATE)
        self.private = self.directory / "NX-Bootloader.bin"
        self.previous = self.directory / "previous bootloader.bin"
        self.app = self.directory / "programmer build.bin"
        self.update = self.directory / "DAPlink.upd"

    def run_tool(self, *args):
        return subprocess.run(
            [sys.executable, str(TOOL), *map(str, args)],
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def pair(self, *, output=None, previous=None):
        args = () if previous is None else ("--previous-bootloader", previous)
        return self.run_tool("pair", "--template", self.template, "--output", output or self.private, *args)

    def pack(self, *, output=None):
        return self.run_tool("pack", "--bootloader", self.private, "--app", self.app,
                             "--output", output or self.update)

    def make_app(self, length, sp=0x2000C000, reset=APP_START + 9):
        data = (struct.pack("<II", sp, reset) + b"\xA5" * max(0, length - 8))[:length]
        self.app.write_bytes(data)
        return data

    def boot_with_slot(self, slot):
        # A valid existing fleet record around an intentionally chosen upgrade slot.
        prefix = BOOT_TEMPLATE.ljust(UPDATE_SLOT, b"\xFF") + slot
        fleet_key = bytes(range(96, 128))
        body = b"NXFLEET1" + fleet_key + sha256(prefix).digest()
        return prefix + (body + struct.pack("<I", crc32(body))).ljust(128, b"\xFF")

    def upgrade_key(self, boot):
        slot = boot[UPDATE_SLOT:FLEET_SLOT]
        self.assertEqual(slot[:8], b"NXUPKEY1")
        self.assertEqual(slot[40:44], struct.pack("<I", crc32(slot[:40])))
        self.assertEqual(slot[44:], b"\xFF" * 20)
        key = slot[8:40]
        self.assertGreater(len(set(key)), 1)
        return key

    def test_pair_preserves_existing_sealing_key_and_adds_independent_upgrade_key(self):
        latest, image_key = pair_bootloader(BOOT_TEMPLATE.removesuffix(UPDATE_MARKER))
        self.previous.write_bytes(latest)
        run = self.pair(previous=self.previous)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.previous.read_bytes(), latest)

        boot, paired_image_key = read_paired_bootloader(self.private)
        self.assertEqual(paired_image_key, image_key)
        self.assertEqual(boot[:UPDATE_SLOT], BOOT_TEMPLATE.ljust(UPDATE_SLOT, b"\xFF"))
        update_key = self.upgrade_key(boot)
        self.assertNotEqual(update_key, image_key)
        self.assertNotIn(update_key.hex(), run.stdout)
        self.assertNotIn(image_key.hex(), run.stdout)

    def test_pair_reuses_both_keys_for_same_fleet(self):
        self.previous.write_bytes(self.boot_with_slot(self.valid_slot()))
        self.template.write_bytes(BOOT_TEMPLATE + b"recompiled code")
        run = self.pair(previous=self.previous)
        self.assertEqual(run.returncode, 0, run.stderr)
        boot, image_key = read_paired_bootloader(self.private)
        self.assertEqual(image_key, bytes(range(96, 128)))
        self.assertEqual(self.upgrade_key(boot), bytes(range(32)))
        self.assertTrue(boot.startswith(BOOT_TEMPLATE + b"recompiled code"))

    def test_fresh_pair_generates_different_keys(self):
        self.assertEqual(self.pair().returncode, 0)
        self.assertEqual(self.pair(output=self.previous).returncode, 0)
        first, first_key = read_paired_bootloader(self.private)
        second, second_key = read_paired_bootloader(self.previous)
        self.assertNotEqual(first_key, second_key)
        self.assertNotEqual(self.upgrade_key(first), self.upgrade_key(second))

    def test_pair_rejects_a_wrong_marker_or_overlap(self):
        for template in (b"legacy", BOOT_TEMPLATE.removesuffix(UPDATE_MARKER),
                         BOOT_TEMPLATE.ljust(UPDATE_SLOT + 1, b"\xFF")):
            with self.subTest(length=len(template)):
                self.template.write_bytes(template)
                run = self.pair()
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertFalse(self.private.exists())

    def test_pack_authenticates_header_index_and_actual_bytes_of_each_page(self):
        key = bytes(range(32))
        self.private.write_bytes(self.boot_with_slot(self.valid_slot()))
        data = self.make_app(2048 * 2 + 5)

        run = self.pack()
        self.assertEqual(run.returncode, 0, run.stderr)
        result = self.update.read_bytes()
        header = result[:28]
        magic, length, nonce = struct.unpack("<8sI16s", header)
        self.assertEqual((magic, length), (b"NXUPD1\0\0", len(data)))
        self.assertEqual(len(result), 28 + len(data) + 3 * 16)
        self.assertNotIn(key, result)

        cursor = 28
        for index, page in enumerate((data[:2048], data[2048:4096], data[4096:])):
            self.assertEqual(result[cursor:cursor + len(page)], page)
            expected = hmac.new(key, b"NX-USB-APP-v1" + header + struct.pack("<I", index) + page, sha256)
            cursor += len(page)
            self.assertEqual(result[cursor:cursor + 16], expected.digest()[:16])
            cursor += 16

        self.assertEqual(self.pack().returncode, 0)
        self.assertNotEqual(self.update.read_bytes()[12:28], nonce)

    @staticmethod
    def valid_slot():
        body = b"NXUPKEY1" + bytes(range(32))
        return (body + struct.pack("<I", crc32(body))).ljust(64, b"\xFF")

    def test_pack_rejects_legacy_truncated_or_malformed_paired_bootloaders(self):
        valid_slot = self.valid_slot()
        bad_key_body = b"NXUPKEY1" + b"\0" * 32
        legacy = pair_bootloader(BOOT_TEMPLATE.removesuffix(UPDATE_MARKER))[0]
        self.make_app(128)
        for boot in (legacy, self.boot_with_slot(valid_slot)[:-1],
                     self.boot_with_slot(b"NOUPKEY1" + valid_slot[8:]),
                     self.boot_with_slot(valid_slot[:40] + b"\0" * 4 + valid_slot[44:]),
                     self.boot_with_slot(valid_slot[:-1] + b"\0"),
                     self.boot_with_slot((bad_key_body + struct.pack("<I", crc32(bad_key_body))).ljust(64, b"\xFF")),
                     self.boot_with_slot(b"\xFF" * 64)):
            with self.subTest(slot=boot[UPDATE_SLOT:UPDATE_SLOT + 8], length=len(boot)):
                self.private.write_bytes(boot)
                self.update.write_bytes(b"existing output")
                run = self.pack()
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertEqual(self.update.read_bytes(), b"existing output")

    def test_pair_refuses_broken_update_key_in_a_previous_usb_fleet(self):
        self.previous.write_bytes(self.boot_with_slot(b"\xFF" * 64))
        run = self.pair(previous=self.previous)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertFalse(self.private.exists())

    def test_pack_validates_image_size_stack_and_thumb_reset_vector(self):
        self.private.write_bytes(self.boot_with_slot(self.valid_slot()))
        for length, sp, reset in (
            (7, 0x2000C000, APP_START + 1),
            (0x30001, 0x2000C000, APP_START + 1),
            (128, 0x20000000, APP_START + 1),
            (128, 0x2000C008, APP_START + 1),
            (128, 0x20000004, APP_START + 1),
            (128, 0x2000C000, APP_START + 8),
            (128, 0x2000C000, APP_START + 128 + 1),
            (129, 0x2000C000, APP_START + 128 + 1),
            (128, 0x2000C000, APP_START - 1),
        ):
            with self.subTest(length=length, stack=sp, reset=reset):
                self.make_app(length, sp, reset)
                run = self.pack()
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertFalse(self.update.exists())

        for length in (8, 0x30000):
            with self.subTest(length=length):
                self.make_app(length, reset=APP_START + 1)
                run = self.pack()
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(struct.unpack_from("<I", self.update.read_bytes(), 8)[0], length)

    def test_output_cannot_overwrite_an_input_even_through_an_alias(self):
        original = self.boot_with_slot(self.valid_slot())
        self.private.write_bytes(original)
        self.make_app(64)
        alias = self.directory / "different path.bin"
        os.link(self.private, alias)
        for path in (self.private, alias, self.app):
            with self.subTest(path=path.name):
                before = path.read_bytes()
                self.assertEqual(self.pack(output=path).returncode, 2)
                self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.pair(output=self.template).returncode, 2)
        self.assertEqual(self.template.read_bytes(), BOOT_TEMPLATE)
        self.assertEqual(self.pair(output=alias, previous=self.private).returncode, 2)
        self.assertEqual(alias.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
