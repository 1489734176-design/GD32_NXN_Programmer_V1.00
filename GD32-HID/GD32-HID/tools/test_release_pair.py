from binascii import crc32
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
import unittest
from unittest.mock import patch

from publisher_secret import load_sealing_key, pair_bootloader, read_paired_bootloader


TEMPLATE = bytes.fromhex("00c0002009010008") + b"NXBL-FLEET-v1\0"
BOOT_SIZE = 0xC000
RECORD_OFFSET = 0xBF80


class ReleasePairTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.boot_path = Path(temp) / "NX-Bootloader.bin"

    def test_new_pair_matches_the_programmer_flash_record(self):
        boot, key = pair_bootloader(TEMPLATE)
        prefix = TEMPLATE.ljust(RECORD_OFFSET, b"\xff")
        self.assertEqual(boot[:RECORD_OFFSET], prefix)
        self.assertEqual(len(boot), BOOT_SIZE)
        self.assertEqual(len(key), 32)
        self.assertGreater(len(set(key)), 1)
        body = b"NXFLEET1" + key + sha256(prefix).digest()
        record = body + crc32(body).to_bytes(4, "little")
        self.assertEqual(boot[RECORD_OFFSET:], record.ljust(128, b"\xff"))
        self.boot_path.write_bytes(boot)
        self.assertEqual(read_paired_bootloader(self.boot_path), (boot, key))
        self.assertNotEqual(pair_bootloader(TEMPLATE)[1], key)

    def test_template_cannot_overlap_key_slot_or_pair_a_legacy_bootloader(self):
        for boot in (b"old bootloader", TEMPLATE.ljust(RECORD_OFFSET + 1, b"\xff")):
            with self.subTest(length=len(boot)), self.assertRaises(ValueError):
                pair_bootloader(boot)

    def test_read_rejects_modified_prefix_record_or_tail(self):
        boot, _ = pair_bootloader(TEMPLATE)
        for offset in (0, RECORD_OFFSET + 8, BOOT_SIZE - 1):
            with self.subTest(offset=offset):
                corrupted = bytearray(boot)
                corrupted[offset] ^= 1
                self.boot_path.write_bytes(corrupted)
                with self.assertRaises(ValueError):
                    read_paired_bootloader(self.boot_path)

    def test_frozen_publisher_uses_generated_key_even_with_an_external_path(self):
        boot, source_key = pair_bootloader(TEMPLATE)
        self.boot_path.write_bytes(boot)
        module = ModuleType("writer_resources")
        module.read_resource = lambda name: bytes(range(32)) if name == 'fleet' else None
        with (patch.object(sys, "frozen", True, create=True),
              patch.dict(sys.modules, {module.__name__: module}),
              patch.dict(os.environ, NX_PUBLISHER_BOOTLOADER=str(self.boot_path))):
            self.assertEqual(load_sealing_key(), bytes(range(32)))
            self.assertNotEqual(load_sealing_key(), source_key)
            module.read_resource = lambda name: bytes(32)
            with self.assertRaises(ValueError):
                load_sealing_key()

    def test_source_execution_reads_explicit_matching_bootloader(self):
        boot, key = pair_bootloader(TEMPLATE)
        self.boot_path.write_bytes(boot)
        with patch.dict(os.environ, NX_PUBLISHER_BOOTLOADER=str(self.boot_path)):
            self.assertEqual(load_sealing_key(), key)

    def run_keil_hook(self, template, output, key_source=None):
        template_path = self.boot_path.with_name("DAPlink.template.bin")
        template_path.write_bytes(template)
        hook = Path(__file__).with_name("keil_bootloader.py")
        env = os.environ.copy()
        env.pop("NX_PUBLISHER_BOOTLOADER", None)
        if key_source is not None:
            env["NX_PUBLISHER_BOOTLOADER"] = str(key_source)
        return subprocess.run([sys.executable, "-B", str(hook), str(template_path), str(output)],
                              env=env, capture_output=True, text=True, check=False)

    def test_keil_hook_rebuilds_a_flashable_bin_without_changing_the_key(self):
        previous, key = pair_bootloader(TEMPLATE)
        output = self.boot_path.with_name("DAPlink.bin")
        output.write_bytes(previous)
        changed_code = TEMPLATE[:8] + b"new bootloader code"

        result = self.run_keil_hook(changed_code, output)

        self.assertEqual(result.returncode, 0, result.stderr)
        rebuilt, rebuilt_key = read_paired_bootloader(output)
        self.assertTrue(rebuilt.startswith(changed_code))
        self.assertEqual(len(rebuilt), BOOT_SIZE)
        self.assertEqual(rebuilt_key, key)
        self.assertNotEqual(rebuilt[RECORD_OFFSET:], previous[RECORD_OFFSET:])

    def test_debug_target_reuses_factory_pair_even_after_a_different_debug_build(self):
        factory = self.boot_path.with_name('DAPlink.bin')
        factory.write_bytes(pair_bootloader(TEMPLATE, key=bytes(range(32)))[0])
        debug = self.boot_path.with_name('DAPlink-USBDISK.bin')
        debug.write_bytes(pair_bootloader(TEMPLATE, key=bytes(reversed(range(32))))[0])
        before = factory.read_bytes()
        result = self.run_keil_hook(TEMPLATE + b'debug', debug)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(read_paired_bootloader(debug)[1], bytes(range(32)))
        self.assertEqual(factory.read_bytes(), before)

    def test_failed_keil_hook_preserves_previous_pair(self):
        previous, _ = pair_bootloader(TEMPLATE)
        output = self.boot_path.with_name("DAPlink.bin")
        output.write_bytes(previous)
        self.boot_path.write_bytes(b"damaged bootloader")

        result = self.run_keil_hook(TEMPLATE, output, self.boot_path)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid paired NX bootloader", result.stderr)
        self.assertEqual(output.read_bytes(), previous)


if __name__ == "__main__":
    unittest.main()
