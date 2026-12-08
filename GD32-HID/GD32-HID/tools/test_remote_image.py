import struct
import unittest
from dataclasses import replace
from hashlib import sha256

import remote_image


def make_image():
    # 17-word algorithm header, 12-byte blob, 4-byte OPT capacity.
    algorithm = struct.pack('<17I', *([0] * 13), 12, 1, 0x1FFFF800, 4) + b'A' * 12
    return remote_image.RemoteImage(12, 'MM32', 'line 2', '012_demo.bin', 'mm32.bin',
                                    True, True, 9, b'\x01\x02\xff', algorithm, b'\xa5\x5a')


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.image = make_image()

    def test_round_trip_preserves_bytes_quota_and_channel(self):
        self.assertEqual(remote_image.RemoteImage.decode(self.image.encode()), self.image)
        info = self.image.summary()
        self.assertEqual((info['slot'], info['checksum'], info['program_size'], info['opt_size']),
                         (12, 258, 3, 2))
        self.assertEqual(info['program_sha256'], sha256(b'\x01\x02\xff').hexdigest())
        legacy = replace(self.image, chip='', desc='D' * 24, opt=None, channel_b=None,
                         quota_enabled=False, quota_remaining=0)
        self.assertEqual(remote_image.RemoteImage.decode(legacy.encode()), legacy)
        self.assertIsNone(legacy.summary()['opt_sha256'])

    def test_refuses_corrupted_truncated_or_oversized_package(self):
        package = self.image.encode()
        for invalid in (package[:-1], package + b'x', package[:-1] + b'\x00',
                        b'A' * (remote_image.MAX_PACKAGE_BYTES + 1)):
            with self.subTest(size=len(invalid)), self.assertRaises(ValueError):
                remote_image.RemoteImage.decode(invalid)

    def test_rejects_unsafe_names_invalid_settings_and_incompatible_opt(self):
        standard = struct.pack('<14I', *([0] * 13), 12) + b'B' * 12
        self.assertEqual(replace(self.image, algorithm=standard, opt=None).algorithm, standard)
        for changes in (dict(slot=True), dict(slot=100), dict(program_name='../demo.bin'),
                        dict(algorithm_name='0:bad'), dict(program_name='CON.bin'),
                        dict(desc='bad\x01'), dict(quota_remaining=100001),
                        dict(quota_enabled=False), dict(channel_b=1), dict(algorithm=standard),
                        dict(opt=b'a' * 5), dict(algorithm=b'\0' * 68),
                        dict(program=b''), dict(program=b'X' * 102401)):
            with self.subTest(changes=list(changes)), self.assertRaises(ValueError):
                replace(self.image, **changes)

    def test_validates_remote_metadata_before_usb_access(self):
        summary = self.image.summary()
        remote_image.validate_summary(dict(summary, revision='42', remaining=1))
        for fields in (dict(program_size=-1), dict(algorithm_size=True),
                       dict(opt_sha256=None), dict(checksum=-1), dict(chip='X' * 17)):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                remote_image.validate_summary(dict(summary, **fields))


if __name__ == '__main__':
    unittest.main()
