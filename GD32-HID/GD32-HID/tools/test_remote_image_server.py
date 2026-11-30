"""通过回环 HTTP 和临时数据库验证远程镜像发布与领取。"""
import base64
import concurrent.futures
import http.client
import json
import os
import secrets
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from remote_image_client import ClaimOutcomeUnknown, RemoteImageClient, RemoteImageError, RemoteImageRejected
from remote_image_server import create_server, load_or_create_key, main
from remote_image import RemoteImage


@contextmanager
def running(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield "http://127.0.0.1:%d" % server.server_port
        finally:
            server.shutdown()
            thread.join()


class ServiceTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(directory) / "images.sqlite3"
        self.key = "publisher-only-key"
        self.server = create_server("127.0.0.1", 0, self.db, self.key)
        self.url = self.enterContext(running(self.server))
        self.client = RemoteImageClient(self.url, self.key)
        self.reader = RemoteImageClient(self.url)
        fixtures = Path(__file__).resolve().parents[3] / "FLASH文件/本地镜像/download/firmware"
        self.image = RemoteImage(slot=17, chip="MM32G0001A", desc="slot 017",
                                 program_name="app.bin", algorithm_name="MM32G001-OPT_ext.bin",
                                 channel_b=False, quota_enabled=True, quota_remaining=73,
                                 program=b"\x01\x05\xff", algorithm=(fixtures / "MM32G001-OPT_ext.bin").read_bytes())

    def request(self, path, body=None, headers=None, *, response_headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        try:
            connection.request("GET" if body is None else "POST", path, body, headers or {})
            response = connection.getresponse()
            if response_headers is not None:
                response_headers.update(response.headers.items())
            return response.status, response.read()
        finally:
            connection.close()

    def test_browser_home_lists_only_metadata_and_does_not_charge(self):
        self.assertIn('暂无已发布镜像', self.request('/')[1].decode())
        self.client.publish(replace(self.image, desc='<safe>'), 'private-code', 2)
        headers = {}
        status, body = self.request('/', response_headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Type'], 'text/html; charset=utf-8')
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        page = body.decode()
        for value in (str(self.db.parent), '017', 'app.bin', '&lt;safe&gt;'):
            self.assertIn(value, page)
        for value in ('<safe>', 'private-code', self.key, base64.b64encode(self.image.encode()).decode()):
            self.assertNotIn(value, page)
        self.assertEqual(self.reader.query(17, 'private-code')['used'], 0)
        for path in ('/publisher.key', '/images.sqlite3', '/local/open-folder'):
            self.assertEqual(self.request(path)[0], 404)

    def test_folder_action_requires_loopback_and_same_origin_and_uses_fixed_path(self):
        self.server.open_folder_supported = True
        self.assertIn('打开文件夹', self.request('/')[1].decode())
        host = f'127.0.0.1:{self.server.server_port}'
        origin = {'Origin': 'http://' + host}
        with patch('os.startfile', create=True) as show:
            for headers in ({}, {'Origin': 'null'}, {'Origin': 'https://other.invalid'},
                            dict(origin, Host='other.invalid'), dict(origin, **{'Sec-Fetch-Site':'cross-site'})):
                self.assertEqual(self.request('/local/open-folder', b'', headers)[0], 403)
            self.assertEqual(self.request('/', headers={'Host':'other.invalid'})[0], 403)
            self.assertEqual(self.request('/local/open-folder', b'path=C:/', origin)[0], 400)
            from remote_image_server import Handler
            with patch.object(Handler, 'address_string', return_value='192.0.2.17'):
                self.assertEqual(self.request('/', headers={'Host':host})[0], 403)
                self.assertEqual(self.request('/local/open-folder', b'', origin)[0], 403)
            show.assert_not_called()
            headers = {}
            self.assertEqual(self.request('/local/open-folder', b'', origin, response_headers=headers), (303, b''))
            self.assertEqual(headers['Location'], '/')
            show.assert_called_once_with(self.db.parent.resolve())

    def test_headless_home_shows_path_without_folder_action(self):
        self.server.open_folder_supported = False
        status, body = self.request('/')
        self.assertEqual(status, 200)
        self.assertIn(str(self.db.parent.resolve()), body.decode())
        self.assertNotIn('/local/open-folder', body.decode())
        self.assertEqual(self.request('/local/open-folder', b'',
                                      {'Origin': self.url})[0], 404)

    def test_command_line_accepts_host_port_and_data_dir(self):
        data_dir = self.db.parent / '镜像 数据'
        with patch('remote_image_server.create_server') as create, patch('builtins.print'):
            server = create.return_value.__enter__.return_value
            server.handle_request.side_effect = KeyboardInterrupt
            main(['--host', '0.0.0.0', '--port', '18765', '--data-dir', str(data_dir)])
        key = (data_dir / 'publisher.key').read_text(encoding='ascii').strip()
        create.assert_called_once_with('0.0.0.0', 18765, data_dir / 'images.sqlite3', key)

    @unittest.skipUnless(os.name == 'nt', 'Winsock wildcard/specific-address overlap')
    def test_standalone_does_not_take_over_an_existing_port(self):
        with self.assertRaises(OSError):
            create_server('0.0.0.0', self.server.server_port,
                          self.db.with_name('other.sqlite3'), self.key)
        self.assertFalse(self.db.with_name('other.sqlite3').exists())

    def test_publish_query_claim_and_database_persistence(self):
        status, body = self.request("/health")
        self.assertEqual((status, json.loads(body)), (200, {"status": "ok"}))
        info = self.client.publish(self.image, "000023", 2)
        self.assertTrue(info["published_at"])
        self.assertTrue(info["revision"])
        for name, value in self.image.summary().items():
            self.assertEqual(info[name], value)
        for _ in range(2):
            self.assertEqual(self.reader.query(17, "000023"), info)
        with self.assertRaisesRegex(RemoteImageRejected, "017"):
            self.reader.query(17, "23")
        image, first = self.reader.claim(17, "000023", info["revision"])
        self.assertEqual(image, self.image)
        self.assertEqual((first["limit"], first["used"], first["remaining"]), (2, 1, 1))
        self.server.shutdown()
        with running(create_server("127.0.0.1", 0, self.db, self.key)) as url:
            self.assertEqual(RemoteImageClient(url).query(17, "000023"), first)

    def test_replacement_resets_quota_revokes_old_code_and_keeps_other_slots(self):
        initial = self.client.publish(self.image, "first", 6)
        other = self.client.publish(replace(self.image, slot=18), "first", 9)
        self.reader.claim(17, "first", initial["revision"])
        updated = replace(self.image, program=b"new")
        current = self.client.publish(updated, "second", 3)
        self.assertNotEqual(initial["revision"], current["revision"])
        with self.assertRaises(RemoteImageRejected):
            self.reader.query(17, "first")
        with self.assertRaises(RemoteImageRejected):
            self.reader.claim(17, "second", initial["revision"])
        self.assertEqual(self.reader.query(18, "first"), other)
        self.assertEqual((current["used"], current["remaining"]), (0, 3))
        image, info = self.reader.claim(17, "second", current["revision"])
        self.assertEqual(image, updated)
        self.assertEqual((info["revision"], info["remaining"]), (current["revision"], 2))

    def test_bad_replacement_preserves_working_publication(self):
        initial = self.client.publish(self.image, " 038 ", 3)
        for key in ("", " 038 "):
            with self.assertRaises(RemoteImageRejected):
                RemoteImageClient(self.url, key).publish(self.image, "replacement", 5)
        for limit in (0, -1, True, "1", 2**31):
            with self.subTest(limit=limit), self.assertRaises(RemoteImageRejected):
                self.client.publish(self.image, "replacement", limit)
        body = json.dumps({"slot": 17, "code": "new", "limit": 1,
                           "package": base64.b64encode(b"invalid package").decode()}).encode()
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + self.key}
        self.assertEqual(self.request("/v1/publish", body, headers)[0], 400)
        headers["Content-Length"] = str(2**30)
        self.assertEqual(self.request("/v1/publish", b"", headers)[0], 413)
        with self.assertRaises(RemoteImageRejected):
            self.reader.query(17, "038")
        self.assertEqual(self.reader.query(17, " 038 "), initial)

    def test_parallel_last_claim_is_charged_exactly_once(self):
        revision = self.client.publish(self.image, "read", 1)["revision"]
        start = threading.Barrier(6)

        def claim(_):
            start.wait(3)
            try:
                return self.reader.claim(17, "read", revision)
            except RemoteImageRejected as exc:
                self.assertEqual(exc.status, 409)
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            successes = [outcome for outcome in pool.map(claim, range(6)) if outcome]
        self.assertEqual(len(successes), 1)
        image, info = successes[0]
        self.assertEqual(image, self.image)
        self.assertEqual((info["used"], info["remaining"]), (1, 0))
        self.assertEqual(self.reader.query(17, "read"), info)

    def test_publisher_secret_cannot_be_shared_as_an_extraction_code(self):
        with self.assertRaises(RemoteImageRejected):
            self.client.publish(self.image, self.key, 1)
        with self.assertRaises(RemoteImageRejected):
            self.reader.query(17, self.key)

    def test_invalid_publisher_key_never_appears_in_client_error(self):
        with self.assertRaises((ValueError, RemoteImageError)) as rejected:
            RemoteImageClient(self.url, "test-secret\ninvalid").publish(self.image, "code", 1)
        self.assertNotIn("test-secret", str(rejected.exception))

    def test_incomplete_summary_is_rejected_before_showing_or_claiming(self):
        self.client.publish(self.image, "code", 3)
        # 模拟服务返回旧格式元数据，缺少文件大小、校验和等预检字段。
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE images SET summary = ? WHERE slot = 17", ('{"slot":17}',))
        with self.assertRaises(RemoteImageError):
            self.reader.query(17, "code")

    def test_lost_claim_response_leaves_charge_and_does_not_retry(self):
        revision = self.client.publish(self.image, "code", 3)["revision"]
        reader = self.reader

        class LostResponse(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                reader.claim(17, "code", revision)
                self.send_response(200)
                self.send_header("Content-Length", "30")
                self.end_headers()
                self.wfile.write(b"{")

            def log_message(self, *args):
                pass

        with running(ThreadingHTTPServer(("127.0.0.1", 0), LostResponse)) as url:
            with self.assertRaisesRegex(ClaimOutcomeUnknown, "查询"):
                RemoteImageClient(url).claim(17, "code", revision)
        self.assertEqual(self.reader.query(17, "code")["used"], 1)

    def test_default_secret_persists_and_rejects_empty_keys(self):
        key_file = self.db.parent / "publisher.key"
        key = load_or_create_key(key_file)
        self.assertGreaterEqual(len(key), 32)
        self.assertEqual(key, load_or_create_key(key_file))
        with self.assertRaises(ValueError):
            create_server("127.0.0.1", 0, self.db, "")
        key_file.write_text("", encoding="ascii")
        with self.assertRaises(ValueError):
            load_or_create_key(key_file)

    def test_concurrent_first_start_uses_one_complete_key(self):
        key_file = self.db.parent / "concurrent.key"
        first_started = threading.Event()
        release_first = threading.Event()
        random_token = secrets.token_urlsafe

        def delayed_token(size):
            if not first_started.is_set():
                first_started.set()
                release_first.wait(3)
            return random_token(size)

        with patch("secrets.token_urlsafe", side_effect=delayed_token):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(load_or_create_key, key_file)
                self.assertTrue(first_started.wait(2))
                try:
                    second_key = load_or_create_key(key_file)
                finally:
                    release_first.set()
                self.assertEqual(first.result(2), second_key)
        self.assertEqual(load_or_create_key(key_file), second_key)


if __name__ == "__main__":
    unittest.main()
