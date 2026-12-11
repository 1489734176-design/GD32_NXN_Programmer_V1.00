"""Exercise the memory APIs through the real command encoder and fake USB endpoints."""
import unittest
from unittest.mock import Mock, patch

from probe_device import DAPLinkDevice


PATH = '0:/download/bin/data.bin'
OPEN_READ = b'\x05' + PATH.encode('ascii')
CLOSE = b'\x04'
OK = b'\x00'
ERROR = b'\x01'
BUSY = b'\x02'
EOF = b'\x03'


def open_write(size):
    return b'\x02' + size.to_bytes(4, 'little') + PATH.encode('ascii')


class ProbeMemoryTests(unittest.TestCase):
    def setUp(self):
        self.device = DAPLinkDevice()
        self.device.dev = object()
        self.device.ep_in = Mock()
        self.device.ep_out = Mock()
        for target in ('builtins.open', 'io.open', 'os.open', 'os.mkdir'):
            self.enterContext(patch(target, side_effect=AssertionError('unexpected local file I/O')))

    def exchange(self, *replies):
        self.device.ep_out.reset_mock()
        self.device.ep_in.read.side_effect = iter(replies)

    def assertPackets(self, *expected):
        packets = [bytes(call.args[0]) for call in self.device.ep_out.write.call_args_list]
        self.assertEqual(packets, list(expected))

    def test_sealed_file_digest_requests_one_closed_file_and_checks_reply_framing(self):
        from hashlib import sha256
        digest = sha256(b'test ciphertext').digest()
        packet = b'\x22' + PATH.encode('ascii')
        self.exchange(OK + (1234).to_bytes(4, 'little') + digest)
        self.assertEqual(self.device.file_sha256(PATH), (1234, digest))
        self.assertPackets(packet)
        for reply in (b'', OK, OK + bytes(35), OK + bytes(37), ERROR, BUSY):
            with self.subTest(reply=reply):
                self.exchange(reply)
                with self.assertRaises(RuntimeError):
                    self.device.file_sha256(PATH)
                self.assertPackets(packet)

    def test_sealed_readiness_returns_only_status(self):
        self.exchange(OK)
        self.assertIsNone(self.device.check_sealed_image_support())
        self.assertPackets(b"\x1a")

    def test_sealed_readiness_rejects_unsupported_or_malformed_replies(self):
        for reply in (b"", ERROR, OK + bytes(1), OK + bytes(12)):
            with self.subTest(reply=reply):
                self.exchange(reply)
                with self.assertRaisesRegex(RuntimeError, "固件或配置"):
                    self.device.check_sealed_image_support()

    def test_sealed_readiness_reports_busy(self):
        self.exchange(BUSY)
        with self.assertRaisesRegex(RuntimeError, "正在传输或烧录"):
            self.device.check_sealed_image_support()

    def test_pull_uses_actual_chunk_lengths_and_keeps_final_payload(self):
        data = bytes(range(115))
        for final_status in (EOF, OK):
            with self.subTest(final_status=final_status):
                self.exchange(OK + b'\x73\0\0\0', OK + data[:54], OK + data[54:110],
                              final_status + data[110:], OK)
                result = self.device.pull_bytes(PATH, maximum=115)
                self.assertIsInstance(result, bytes)
                self.assertEqual(result, data)
                self.assertPackets(OPEN_READ, b'\x06\x38', b'\x06\x38', b'\x06\x05', CLOSE)

    def test_pull_rejects_oversize_before_any_read(self):
        self.exchange(OK + b'\xff\xff\xff\xff', OK)
        with self.assertRaises(ValueError):
            self.device.pull_bytes(PATH, maximum=56)
        self.assertPackets(OPEN_READ, CLOSE)

    def test_pull_rejects_invalid_limit_before_open(self):
        with self.assertRaises(ValueError):
            self.device.pull_bytes(PATH, maximum=-1)
        self.assertPackets()

    def test_zero_length_transfers_still_open_and_confirm_close(self):
        self.exchange(OK + bytes(4), OK)
        self.assertEqual(self.device.pull_bytes(PATH, maximum=0), b'')
        self.assertPackets(OPEN_READ, CLOSE)
        self.exchange(OK, OK)
        self.assertEqual(self.device.push_bytes(PATH, b''), 0)
        self.assertPackets(open_write(0), CLOSE)

    def test_failed_open_does_not_transfer_or_close_another_handle(self):
        for reply in (BUSY, ERROR):
            for operation, request in ((lambda: self.device.pull_bytes(PATH, 1), OPEN_READ),
                                       (lambda: self.device.push_bytes(PATH, b'x'), open_write(1))):
                with self.subTest(reply=reply, request=request):
                    self.exchange(reply)
                    with self.assertRaises(RuntimeError):
                        operation()
                    self.assertPackets(request)

    def test_malformed_open_read_closes_without_reading(self):
        for reply in (b'', OK, OK + bytes(5)):
            with self.subTest(reply=reply):
                self.exchange(reply, OK)
                with self.assertRaises(RuntimeError):
                    self.device.pull_bytes(PATH, 2)
                self.assertPackets(OPEN_READ, CLOSE)

    def test_pull_rejects_invalid_chunk_and_closes(self):
        for reply in (ERROR, BUSY, b'', OK, EOF + b'x', OK + b'xyz'):
            with self.subTest(reply=reply):
                self.exchange(OK + b'\x02\0\0\0', reply, OK)
                with self.assertRaises(RuntimeError):
                    self.device.pull_bytes(PATH, 2)
                self.assertPackets(OPEN_READ, b'\x06\x02', CLOSE)

    def test_push_sends_declared_size_and_unpadded_chunks(self):
        data = bytes(range(115))
        self.exchange(OK, OK, OK, OK, OK)
        self.assertEqual(self.device.push_bytes(PATH, data), 115)
        self.assertPackets(open_write(115), b'\x03' + data[:56], b'\x03' + data[56:112],
                           b'\x03' + data[112:], CLOSE)

    def test_push_stops_on_failed_chunk_and_preserves_error_if_close_fails(self):
        data = bytes(range(115))
        for reply in (ERROR, b'', OK + b'bad'):
            with self.subTest(reply=reply):
                self.exchange(OK, OK, reply, OSError('cleanup failed'))
                with self.assertRaises(RuntimeError):
                    self.device.push_bytes(PATH, data)
                self.assertPackets(open_write(115), b'\x03' + data[:56], b'\x03' + data[56:112], CLOSE)

    def test_neither_api_reports_success_without_a_valid_close_ack(self):
        for close_reply in (ERROR, b'', OK + b'bad', OSError('lost close reply')):
            with self.subTest(close_reply=close_reply):
                error = OSError if isinstance(close_reply, OSError) else RuntimeError
                self.exchange(OK + b'\x01\0\0\0', EOF + b'x', close_reply)
                with self.assertRaises(error):
                    self.device.pull_bytes(PATH, 1)
                self.assertPackets(OPEN_READ, b'\x06\x01', CLOSE)
                self.exchange(OK, OK, close_reply)
                with self.assertRaises(error):
                    self.device.push_bytes(PATH, b'x')
                self.assertPackets(open_write(1), b'\x03x', CLOSE)


if __name__ == '__main__':
    unittest.main()
