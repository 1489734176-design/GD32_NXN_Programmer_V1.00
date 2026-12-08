"""通过回环 HTTP 和临时数据库验证远程镜像发布与领取。"""
import base64
import concurrent.futures
import hashlib
import http.client
import json
import os
import secrets
import sqlite3
import struct
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from remote_image_client import ClaimOutcomeUnknown, RemoteImageClient, RemoteImageError, RemoteImageRejected
from remote_image_server import _code_hash, create_server, load_or_create_key, main
from remote_image import RemoteImage
from sealed_image import SealedImage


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
        self.fleet_key_data = bytes(range(32))
        self.server = create_server("127.0.0.1", 0, self.db, self.key)
        self.url = self.enterContext(running(self.server))
        self.client = RemoteImageClient(self.url, self.key, sealing_key=self.fleet_key_data)
        self.reader = RemoteImageClient(self.url)
        fixtures = Path(__file__).resolve().parents[3] / "FLASH文件/本地镜像/download/firmware"
        self.image = RemoteImage(slot=17, chip="MM32G0001A", desc="slot 017",
                                 program_name="app.bin", algorithm_name="MM32G001-OPT_ext.bin",
                                 channel_b=False, quota_enabled=True, quota_remaining=73,
                                 program=b"\x01\x05\xff" * 201, opt=b"\x5a\xa5",
                                 algorithm=(fixtures / "MM32G001-OPT_ext.bin").read_bytes())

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
        for path in ('/publisher.key', '/fleet.key', '/images.sqlite3', '/local/open-folder'):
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
            if name == "checksum" or name.endswith("_sha256"):
                self.assertNotEqual(info[name], value)
            else:
                self.assertEqual(info[name], value)
        self.assertNotIn("device_id", info)
        for _ in range(2):
            self.assertEqual(self.reader.query(17, "000023"), info)
        with self.assertRaisesRegex(RemoteImageRejected, "017"):
            self.reader.query(17, "23")
        image, first = self.reader.claim(17, "000023", info["revision"])
        self.assertEqual(set(image.assets), {"program", "algorithm", "opt"})
        self.assertEqual(info["checksum"], sum(image.assets["program"]))
        for role, name in enumerate(("program", "algorithm", "opt"), 1):
            sealed = image.assets[name]
            header = struct.unpack("<4s16sBBI", sealed[:26])
            self.assertEqual(header, (b"NXS4", bytes.fromhex(info["revision"]),
                                      17, 0x80 | role, len(getattr(self.image, name))))
            self.assertEqual(hashlib.sha256(sealed).hexdigest(), first[name + "_sha256"])
        with closing(sqlite3.connect(self.db)) as db:
            stored, manifest = db.execute("SELECT package, summary FROM images WHERE slot = 17").fetchone()
        self.assertEqual(stored, b"".join(image.assets[name] for name in ("program", "algorithm", "opt")))
        self.assertNotIn(self.image.program, stored)
        self.assertNotIn(self.image.algorithm, stored)
        self.assertNotIn(hashlib.sha256(self.image.opt).hexdigest(), manifest)
        self.assertEqual((first["limit"], first["used"], first["remaining"]), (2, 1, 1))
        self.server.shutdown()
        with running(create_server("127.0.0.1", 0, self.db, self.key)) as url:
            self.assertEqual(RemoteImageClient(url).query(17, "000023"), first)

    def test_publish_sends_only_ciphertext_and_public_summary(self):
        sent = []
        original_send = http.client.HTTPConnection.send

        def send(connection, data):
            if isinstance(data, bytes) and data.startswith(b"{"):
                sent.append(data)
            return original_send(connection, data)

        image = replace(self.image, opt=b"test opt payload")
        with patch.object(http.client.HTTPConnection, "send", send):
            receipt = self.client.publish(image, "test-code", 2)
        self.assertEqual(len(sent), 1)
        body = json.loads(sent[0])
        package = base64.b64decode(body["package"], validate=True)
        self.assertEqual(package[:4], b"NXS4")
        self.assertEqual(set(body), {"slot", "code", "limit", "summary", "package"})
        self.assertEqual(body["summary"], {key: receipt[key] for key in body["summary"]})
        for secret in (image.program, image.algorithm, image.opt, self.fleet_key_data):
            self.assertNotIn(secret, package)
            self.assertNotIn(base64.b64encode(secret), sent[0])
            self.assertNotIn(secret.hex().encode(), sent[0])
            self.assertNotIn(hashlib.sha256(secret).hexdigest().encode(), sent[0])

    def test_v5_publish_rejects_plaintext_before_replacing_existing_image(self):
        published = self.client.publish(self.image, "old-code", 2)
        fields = dict(slot=17, code="replacement", limit=2, summary={
            name: value for name, value in published.items()
            if name not in ("published_at", "limit", "used", "remaining")
        }, package=base64.b64encode(self.image.encode()).decode())
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + self.key}
        self.assertEqual(self.request("/v5/publish", json.dumps(fields), headers)[0], 400)
        self.assertEqual(self.reader.query(17, "old-code"), published)

    def test_v5_publish_validates_ciphertext_headers_digests_and_public_manifest(self):
        from uuid import uuid4

        from publisher_seal import seal_image

        published = self.client.publish(self.image, "old-code", 2)
        asset, summary = seal_image(self.image, self.fleet_key_data, uuid4())
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + self.key}
        for change in (
            {"sealed_suite": "NXS3"}, {"device_id": "0123456789abcdef00112233"}, {"device_id": None},
            {"slot": 18}, {"revision": "0" * 32}, {"checksum": 0},
            {"algorithm_sha256": "0" * 64}, {"opt_size": 0, "opt_sha256": None},
            {"sealing_key": self.fleet_key_data.hex()},
        ):
            with self.subTest(fields=change.keys()):
                fields = dict(slot=17, code="replacement", limit=2, summary=dict(summary, **change),
                              package=base64.b64encode(asset).decode())
                self.assertEqual(self.request("/v5/publish", json.dumps(fields), headers)[0], 400)
        self.assertEqual(self.reader.query(17, "old-code"), published)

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
        self.assertEqual(len(image.assets["program"]), 45)
        self.assertEqual((info["revision"], info["remaining"]), (current["revision"], 2))

    def test_bad_replacement_preserves_working_publication(self):
        initial = self.client.publish(self.image, " 038 ", 3)
        for key in ("", " 038 "):
            with self.assertRaises(RemoteImageRejected):
                RemoteImageClient(self.url, key, sealing_key=self.fleet_key_data).publish(self.image, "replacement", 5)
        for limit in (0, -1, True, "1", 2**31):
            with self.subTest(limit=limit), self.assertRaises(RemoteImageRejected):
                self.client.publish(self.image, "replacement", limit)
        body = json.dumps({"slot": 17, "code": "new", "limit": 1,
                           "package": base64.b64encode(b"invalid package").decode()}).encode()
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + self.key}
        self.assertEqual(self.request("/v5/publish", body, headers)[0], 400)
        headers["Content-Length"] = str(2**30)
        self.assertEqual(self.request("/v5/publish", b"", headers)[0], 413)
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
        self.assertEqual(image.assets["program"][:4], b"NXS4")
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

    def test_remote_plain_http_cannot_receive_a_publish(self):
        remote = RemoteImageClient("http://192.0.2.21:8765", self.key)
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            remote.publish(self.image, "code", 2)
        from remote_image_server import Handler
        with patch.object(Handler, "address_string", return_value="192.0.2.21"):
            status, _ = self.request("/v5/publish", "{}", {"Content-Type": "application/json",
                                                         "Authorization": "Bearer " + self.key})
        self.assertEqual(status, 403)

    def test_invalid_publisher_sealing_key_cannot_replace_a_publication(self):
        original = self.client.publish(self.image, "old", 2)
        for key in (b"", bytes(range(31)), bytes(range(33)), bytes([0xA5]) * 32, "not-bytes"):
            with self.subTest(key=key):
                publisher = RemoteImageClient(self.url, self.key, sealing_key=key)
                with self.assertRaisesRegex(ValueError, "镜像密封密钥"):
                    publisher.publish(self.image, "new", 1)
                self.assertEqual(self.reader.query(17, "old"), original)

    def test_v5_database_query_returns_metadata_only_for_old_sealed_publications(self):
        revision = "00000000000000000000000000001234"
        for slot, fields in (
                (17, {"sealed_suite": "NXS1"}), (18, {}),
                (19, {"sealed_suite": "NXS2"}), (20, {"sealed_suite": "NXS3"})):
            with self.subTest(slot=slot):
                summary = dict(replace(self.image, slot=slot).summary(), device_id="0123456789abcdef00112233", **fields)
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute("""INSERT INTO images (slot,revision,published_at,code_hash,allowance,used,summary,package)
                                  VALUES (?, ?, '2026-11-30T08:00:00+00:00', ?, 2, 1, ?, ?)""",
                               (slot, revision, _code_hash(b"old-code", revision), json.dumps(summary), b"NXS1-old"))
                body = json.dumps({"slot": slot, "code": "old-code"})
                status, raw = self.request("/v5/query", body, {"Content-Type": "application/json"})
                self.assertEqual(status, 200)
                self.assertNotIn("package", json.loads(raw))
                info = self.reader.query(slot, "old-code")
                self.assertEqual(info["sealed_suite"], fields.get("sealed_suite"))
                self.assertNotIn("device_id", info)
                self.assertEqual(info["program_name"], self.image.program_name)
                self.assertIsNone(info["program_sha256"])
                self.assertEqual(info["checksum"], 0)
                with self.assertRaisesRegex(RemoteImageRejected, "重新发布"):
                    self.reader.claim(slot, "old-code", revision)
                self.assertEqual(self.reader.query(slot, "old-code")["used"], 1)

    def test_sealed_asset_matches_independent_multiblock_chacha20_vector(self):
        from publisher_seal import _seal_asset

        package = _seal_asset(bytes(range(256)) * 2 + b"\x00", self.fleet_key_data,
                              bytes(range(16)), 17, 1)
        self.assertEqual(len(package), 571)
        # Generated independently with Node/OpenSSL ChaCha20, HKDF and HMAC.
        self.assertEqual(hashlib.sha256(package).hexdigest(),
                         "3b0cc81972a14a3f5e51e2b2e9fcd6332319455d6aeec8f803ba48b922704193")

    def test_legacy_routes_and_bad_claim_fields_do_not_charge(self):
        info = self.client.publish(self.image, "code", 3)
        claims = {"slot": 17, "code": "code", "revision": info["revision"]}
        headers = {"Content-Type": "application/json"}
        publish = dict(claims, code="replacement", limit=2,
                       package=base64.b64encode(self.image.encode()).decode())
        for version in ("v1", "v2", "v3", "v4"):
            with self.subTest(version=version):
                status, body = self.request(f"/{version}/claim", json.dumps(claims), headers)
                self.assertEqual(status, 409)
                self.assertNotIn("package", json.loads(body))
                self.assertEqual(self.request(f"/{version}/publish", json.dumps(publish),
                                              dict(headers, Authorization="Bearer " + self.key))[0], 409)
        for invalid in (dict(claims, device_id="0123456789abcdef00112233"),
                        {"slot": 17, "code": "code"}):
            status, body = self.request("/v5/claim", json.dumps(invalid), headers)
            self.assertEqual(status, 400)
            self.assertNotIn("package", json.loads(body))
        self.assertEqual(self.reader.query(17, "code")["used"], 0)

    def test_legacy_plaintext_row_can_be_queried_but_cannot_be_claimed(self):
        revision = "00000000000000000000000000001234"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("""INSERT INTO images (slot,revision,published_at,code_hash,allowance,used,summary,package)
                          VALUES (17, ?, '2026-11-30T08:00:00+00:00', ?, 2, 0, ?, ?)""",
                       (revision, _code_hash(b"old-code", revision), json.dumps(self.image.summary()),
                        self.image.encode()))
        status, raw = self.request("/v5/query", '{"slot":17,"code":"old-code"}', {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertNotIn("package", json.loads(raw))
        self.assertNotIn(hashlib.sha256(self.image.opt).hexdigest(), raw.decode())
        info = self.reader.query(17, "old-code")
        self.assertNotIn("device_id", info)
        self.assertEqual(info["checksum"], 0)
        with self.assertRaisesRegex(RemoteImageRejected, "重新发布"):
            self.reader.claim(17, "old-code", revision)
        self.assertEqual(self.reader.query(17, "old-code")["used"], 0)

    def test_plaintext_cannot_escape_a_sealed_row_after_storage_corruption(self):
        info = self.client.publish(self.image, "code", 1)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE images SET package = ? WHERE slot = 17", (self.image.encode(),))
        body = json.dumps({"slot": 17, "code": "code", "revision": info["revision"]})
        status, raw = self.request("/v5/claim", body, {"Content-Type": "application/json"})
        self.assertEqual(status, 503)
        self.assertNotIn("package", json.loads(raw))
        self.assertEqual(self.reader.query(17, "code")["used"], 0)

    def test_claim_for_an_image_without_opt_contains_only_two_assets(self):
        info = self.client.publish(replace(self.image, opt=None), "code", 1)
        image, receipt = self.reader.claim(17, "code", info["revision"])
        self.assertEqual(set(image.assets), {"program", "algorithm"})
        self.assertEqual(image.assets["program"][21], 0x01)
        self.assertEqual(image.assets["algorithm"][21], 0x02)
        self.assertEqual(receipt["opt_size"], 0)
        self.assertIsNone(receipt["opt_sha256"])

    def test_client_rejects_stripped_opt_even_when_included_asset_hashes_match(self):
        info = self.client.publish(self.image, "code", 1)
        image, receipt = self.reader.claim(17, "code", info["revision"])
        receipt = dict(receipt, opt_size=0, opt_sha256=None)
        with self.assertRaisesRegex(ValueError, "program"):
            SealedImage.decode(image.assets["program"] + image.assets["algorithm"], receipt)

    def test_client_rejects_a_sealed_header_with_a_mismatched_role(self):
        info = self.client.publish(self.image, "code", 3)
        claims = {"slot": 17, "code": "code", "revision": info["revision"]}
        status, raw = self.request("/v5/claim", json.dumps(claims), {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        receipt = json.loads(raw)
        package = bytearray(base64.b64decode(receipt["package"]))
        package[21] = 0x82  # Alter the program header's role and update the nonsecret checksums.
        sealed_program = package[:661]  # 26-byte header, 603 data bytes, two 16-byte tags.
        receipt["info"]["program_sha256"] = hashlib.sha256(sealed_program).hexdigest()
        receipt["info"]["checksum"] = sum(sealed_program)
        receipt["package"] = base64.b64encode(package).decode()
        response = json.dumps(receipt).encode("utf-8")

        class BadResponse(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *args):
                pass

        with running(ThreadingHTTPServer(("127.0.0.1", 0), BadResponse)) as url:
            with self.assertRaisesRegex(ClaimOutcomeUnknown, "program"):
                RemoteImageClient(url).claim(17, "code", info["revision"])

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
