"""LAN publishing policy; fixture credentials and temporary databases only."""
import base64
from contextlib import contextmanager
import http.client
import os
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch

from image_reader import ImageReader
from remote_image_client import RemoteImageClient, allows_http_publish
from remote_image_server import Handler, create_server
from test_remote_image import make_image

KEY = bytes(range(32))
APP = struct.pack('<II', 0x20001000, 0x0800C009) + bytes(range(64))


@contextmanager
def server_at(host):
    with tempfile.TemporaryDirectory() as directory:
        with create_server(host, 0, Path(directory) / 'images.sqlite3', 'fixture-publisher') as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02})
            worker.start()
            try:
                yield server
            finally:
                server.shutdown()
                worker.join()


class LanPolicyTests(unittest.TestCase):
    def test_only_explicit_private_ipv4_and_loopback_allow_http(self):
        for host in ('localhost', '127.0.0.1', '::1', '10.0.0.1', '10.255.255.254',
                     '172.16.0.1', '172.31.255.254', '192.168.0.1', '192.168.31.154'):
            with self.subTest(host=host):
                self.assertTrue(allows_http_publish(host))
        for host in ('192.0.2.1', '8.8.8.8', '100.64.1.2', '169.254.1.2', '0.0.0.0',
                     '172.15.0.1', '172.32.0.1', '192.169.0.1', '224.0.0.1', 'fc00::1',
                     '::ffff:192.168.1.2', 'server.local', '192.168.1.2.example.com'):
            with self.subTest(host=host):
                self.assertFalse(allows_http_publish(host))

    def test_both_publish_operations_allow_lan_http_and_keep_sealing(self):
        for url in ('http://192.168.31.154:8765', 'http://10.1.2.3:8765',
                    'http://172.16.1.2:8765', 'https://publisher.example.com'):
            client = RemoteImageClient(url, 'fixture-publisher', sealing_key=KEY)

            def sent(action, payload, *args):
                self.assertTrue(base64.b64decode(payload['package']).startswith(b'NXS4'))
                self.assertEqual(args[0], {'Authorization': 'Bearer fixture-publisher'})
                summary = dict(payload['summary'])
                if action == 'publish':
                    summary['limit'] = payload['limit']
                return {'info': summary}

            with self.subTest(url=url), patch.object(client, '_request', side_effect=sent) as image, \
                    patch.object(client, '_exchange', side_effect=sent) as firmware:
                client.publish(make_image(), 'fixture-code', 2)
                client.publish_firmware(APP, 'DAPlink.bin', 'fixture-firmware')
                image.assert_called_once()
                firmware.assert_called_once()

    def test_public_http_stops_before_network_or_key_loading(self):
        for host in ('192.0.2.1', '8.8.8.8', 'server.local', '100.64.1.2'):
            client = RemoteImageClient('http://' + host)
            with self.subTest(host=host), patch.object(client, '_exchange') as network, \
                    patch('publisher_secret.load_sealing_key') as key:
                with self.assertRaisesRegex(ValueError, 'HTTPS'):
                    client.publish(make_image(), 'fixture-code', 2)
                with self.assertRaisesRegex(ValueError, 'HTTPS'):
                    client.publish_firmware(APP, 'DAPlink.bin', 'fixture-code')
                network.assert_not_called()
                key.assert_not_called()

    def test_server_checks_actual_peer_and_credentials_for_both_routes(self):
        with server_at('127.0.0.1') as server:
            for action in ('publish', 'firmware-publish'):
                for peer, auth, status in (('192.168.31.10', '', 403),
                                           ('192.168.31.10', 'Bearer wrong', 403),
                                           ('192.168.31.10', 'Bearer fixture-publisher', 400),
                                           ('10.1.2.3', 'Bearer fixture-publisher', 400),
                                           ('172.16.0.1', 'Bearer fixture-publisher', 400),
                                           ('8.8.8.8', 'Bearer fixture-publisher', 403)):
                    with self.subTest(action=action, peer=peer, status=status):
                        conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                        try:
                            with patch.object(Handler, 'address_string', return_value=peer):
                                conn.request('POST', '/v5/' + action, '{}', {
                                    'Content-Type': 'application/json', 'Authorization': auth,
                                    'X-Forwarded-For': '127.0.0.1', 'Forwarded': 'for=127.0.0.1'})
                                response = conn.getresponse()
                                self.assertEqual(response.status, status)
                                response.read()
                        finally:
                            conn.close()

    @unittest.skipUnless(os.environ.get('NX_TEST_LAN_IP'), 'Set NX_TEST_LAN_IP for real LAN-address requests')
    def test_lan_socket_publishes_and_customer_reads_without_touching_live_service(self):
        host = os.environ['NX_TEST_LAN_IP']
        self.assertTrue(allows_http_publish(host))
        with server_at(host) as server:
            url = f'http://{host}:{server.server_port}'
            client = RemoteImageClient(url, 'fixture-publisher', sealing_key=KEY)
            reader = ImageReader(url)
            info = client.publish(make_image(), 'fixture-code', 3)
            self.assertEqual(reader.query(12, 'fixture-code')['remaining'], 3)
            package, receipt = reader.claim(12, 'fixture-code', info['revision'])
            self.assertEqual(receipt['remaining'], 2)
            self.assertTrue(package.assets['program'].startswith(b'NXS4'))
            fw = client.publish_firmware(APP, 'DAPlink.bin', 'fixture-firmware')
            package, receipt = reader.download_firmware('fixture-firmware')
            self.assertEqual(fw['checksum'], receipt['checksum'])
            self.assertTrue(package.startswith(b'NXS4'))


if __name__ == '__main__':
    unittest.main()
