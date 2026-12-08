"""Windows 和 Linux 镜像发布服务。运行 python remote_image_server.py 启动。"""
import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import signal
import socket
import sqlite3
import tempfile
import threading
from contextlib import closing
from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from firmware_package import MAX_JSON_BYTES as FIRMWARE_JSON_BYTES
from firmware_package import MAX_PACKAGE_BYTES as FIRMWARE_PACKAGE_BYTES
from firmware_package import burn_code, check_package
from firmware_package import validate_summary as validate_firmware_summary
from image_reader import MAX_JSON_BYTES, MAX_SEALED_BYTES, PROTOCOL_VERSION
from remote_image import validate_summary
from remote_image_client import DEFAULT_KEY_PATH, allows_http_publish, validate_publisher_key
from sealed_image import ASSET_ROLES, SEALED_SUITE, SealedImage, revision_bytes


LOOPBACK = "127.0.0.1"
SERVICE_PORT = 8765

_PUBLIC_SUMMARY_FIELDS = {
    "slot", "chip", "desc", "program_name", "algorithm_name", "channel_b",
    "quota_enabled", "quota_remaining", "checksum", "revision", "sealed_suite",
    *(f"{name}_{suffix}" for name in ASSET_ROLES for suffix in ("size", "sha256")),
}
_OPTIONAL_SUMMARY_FIELDS = {"note"}
_ACCEPTED_SUMMARY_FIELDS = _PUBLIC_SUMMARY_FIELDS | _OPTIONAL_SUMMARY_FIELDS


class Rejected(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _code_bytes(code):
    if not isinstance(code, str) or not code.strip():
        raise Rejected(400, "请输入提取码")
    raw = code.encode("utf-8")
    if len(raw) > 128:
        raise Rejected(400, "提取码超过 128 字节")
    return raw


def _code_hash(code, revision):
    return hashlib.pbkdf2_hmac("sha256", code, bytes.fromhex(revision), 150000)


_FIRMWARE_CODE_SALT = b"NX firmware extraction code v1"
IMAGE_ACTIONS = ("publish", "query", "claim")
FIRMWARE_ACTIONS = ("firmware-publish", "firmware-download")


def _firmware_index(code):
    # Customers enter only the extraction code, so every firmware row shares one
    # salt and the stretched code is the lookup key. The row holds ciphertext only.
    return hashlib.pbkdf2_hmac("sha256", code, _FIRMWARE_CODE_SALT, 150000)


def _firmware_info(summary, published_at, downloads):
    return dict(summary, published_at=published_at, downloads=downloads)


def _info(summary, revision, published_at, limit, used):
    return dict(summary, revision=revision, published_at=published_at,
                limit=limit, used=used, remaining=limit - used)


class ImageStore:
    def __init__(self, db_path):
        self.path = Path(db_path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS images (
                slot INTEGER PRIMARY KEY CHECK (slot BETWEEN 0 AND 99),
                revision TEXT NOT NULL, published_at TEXT NOT NULL, code_hash BLOB NOT NULL,
                allowance INTEGER NOT NULL CHECK (allowance > 0),
                used INTEGER NOT NULL CHECK (used BETWEEN 0 AND allowance),
                summary TEXT NOT NULL, package BLOB NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS firmware (
                code_index BLOB PRIMARY KEY, revision TEXT NOT NULL, published_at TEXT NOT NULL,
                downloads INTEGER NOT NULL CHECK (downloads >= 0),
                summary TEXT NOT NULL, package BLOB NOT NULL)""")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def published_entries(self):
        # The browser must never load packages, extraction-code hashes or key material.
        with closing(self.connect()) as db:
            return db.execute("""SELECT slot, published_at, summary, allowance, used
                                 FROM images ORDER BY slot""").fetchall()

    def publish(self, slot, code, request):
        limit = request.get("limit")
        if type(limit) is not int or not 1 <= limit <= 2147483647:
            raise Rejected(400, "领取次数必须是 1 至 2147483647 的整数")
        if set(request) != {"slot", "code", "limit", "summary", "package"}:
            raise Rejected(400, "缺少密封镜像包或公开清单")
        summary = request["summary"]
        if (not isinstance(summary, dict)
                or not (_PUBLIC_SUMMARY_FIELDS <= summary.keys() <= _ACCEPTED_SUMMARY_FIELDS)):
            raise Rejected(400, "密封镜像公开清单字段不完整或含有多余字段")
        if summary["sealed_suite"] != SEALED_SUITE:
            raise Rejected(400, "密封镜像版本不受支持，请更新 NX Writer 后重新发布")
        validate_summary(summary)
        if summary["slot"] != slot:
            raise Rejected(400, "上传的镜像号与镜像包不一致")
        revision = summary["revision"]
        revision_bytes(revision)
        encoded = request["package"]
        if not isinstance(encoded, str):
            raise Rejected(400, "缺少密封镜像包")
        package = base64.b64decode(encoded, validate=True)
        if len(package) > MAX_SEALED_BYTES:
            raise Rejected(413, "密封镜像包超过长度上限")
        SealedImage.decode(package, summary)
        published_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        digest = _code_hash(code, revision)
        with closing(self.connect()) as db, db:
            db.execute("""INSERT OR REPLACE INTO images
                          (slot, revision, published_at, code_hash, allowance, used, summary, package)
                          VALUES (?, ?, ?, ?, ?, 0, ?, ?)""",
                       (slot, revision, published_at, digest, limit, json.dumps(summary), package))
        return {"info": _info(summary, revision, published_at, limit, 0)}

    def retrieve(self, slot, code, expected_revision=None):
        claim = expected_revision is not None
        with closing(self.connect()) as db, db:
            if claim:
                # 锁定槽版本直到领取次数提交，发布和并发领取均不能穿插。
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT revision, published_at, code_hash, allowance, used, summary
                                FROM images WHERE slot = ?""", (slot,)).fetchone()
            if row is None or not hmac.compare_digest(row["code_hash"], _code_hash(code, row["revision"])):
                raise Rejected(404, f"镜像号 {slot:03d} 与提取码不匹配，或该槽尚未发布")
            summary = json.loads(row["summary"])
            stored_suite = summary.get("sealed_suite")
            sealed = (stored_suite == SEALED_SUITE
                      and _PUBLIC_SUMMARY_FIELDS <= summary.keys() <= _ACCEPTED_SUMMARY_FIELDS)
            validate_summary(summary, require_digests=sealed)
            summary = {name: value for name, value in summary.items() if name in _ACCEPTED_SUMMARY_FIELDS}
            if not sealed:
                if claim:
                    raise Rejected(409, "旧版镜像需要由发布者重新发布")
                for name in ASSET_ROLES:
                    summary[name + "_sha256"] = None
                summary["checksum"] = 0
                summary["sealed_suite"] = stored_suite if stored_suite in ("NXS1", "NXS2", "NXS3") else None
            info = _info(summary, row["revision"], row["published_at"], row["allowance"], row["used"])
            response = {"info": info}
            if claim:
                if row["revision"] != expected_revision:
                    raise Rejected(409, "发布版本已更新，请重新查询镜像")
                if info["remaining"] == 0:
                    raise Rejected(409, "镜像领取次数已用尽")
                package = db.execute("SELECT package FROM images WHERE slot = ?", (slot,)).fetchone()[0]
                try:
                    SealedImage.decode(package, info)
                except (TypeError, ValueError):
                    raise Rejected(503, "服务端密封镜像校验失败，请由发布者重新发布") from None
                db.execute("UPDATE images SET used = used + 1 WHERE slot = ?", (slot,))
                info["used"] += 1
                info["remaining"] -= 1
                response["package"] = base64.b64encode(package).decode("ascii")
        # SQLite 已提交。即使后续客户端断开，次数也保留。
        return response

    def firmware_entries(self):
        # Like published_entries: never load packages or code digests for the browser.
        with closing(self.connect()) as db:
            return db.execute("""SELECT published_at, downloads, summary FROM firmware
                                 ORDER BY published_at DESC""").fetchall()

    def publish_firmware(self, code, request):
        if set(request) != {"code", "summary", "package"}:
            raise Rejected(400, "缺少升级固件密文或公开清单")
        summary = request["summary"]
        try:
            validate_firmware_summary(summary)
        except ValueError as exc:
            raise Rejected(400, str(exc)) from None
        encoded = request["package"]
        if not isinstance(encoded, str):
            raise Rejected(400, "缺少升级固件密文")
        package = base64.b64decode(encoded, validate=True)
        if len(package) > FIRMWARE_PACKAGE_BYTES:
            raise Rejected(413, "升级固件密文超过长度上限")
        try:
            check_package(package, summary)
        except ValueError as exc:
            raise Rejected(400, str(exc)) from None
        published_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(self.connect()) as db, db:
            # 同一提取码重新上传即覆盖原固件，下载次数从 0 开始。
            db.execute("""INSERT OR REPLACE INTO firmware
                          (code_index, revision, published_at, downloads, summary, package)
                          VALUES (?, ?, ?, 0, ?, ?)""",
                       (_firmware_index(code), summary["revision"], published_at,
                        json.dumps(summary), package))
        return {"info": _firmware_info(summary, published_at, 0)}

    def download_firmware(self, code):
        index = _firmware_index(code)
        with closing(self.connect()) as db, db:
            row = db.execute("""SELECT published_at, downloads, summary, package
                                FROM firmware WHERE code_index = ?""", (index,)).fetchone()
            if row is None:
                raise Rejected(404, "提取码不正确，或该提取码没有对应的升级固件")
            summary = json.loads(row["summary"])
            try:
                package = check_package(row["package"], summary)
            except (TypeError, ValueError):
                raise Rejected(503, "服务端升级固件校验失败，请由发布者重新上传") from None
            db.execute("UPDATE firmware SET downloads = downloads + 1 WHERE code_index = ?", (index,))
        info = _firmware_info(summary, row["published_at"], row["downloads"] + 1)
        return {"info": info, "package": base64.b64encode(package).decode("ascii")}


def _home_page(store, open_folder_supported):
    lines = []
    for entry in store.published_entries():
        summary = json.loads(entry["summary"])
        published = datetime.fromisoformat(entry["published_at"]).astimezone()
        cells = (f'{entry["slot"]:03d}', summary.get("program_name") or "—",
                 summary.get("desc") or "—", published.strftime("%Y-%m-%d %H:%M:%S"),
                 f'{entry["used"]} / {entry["allowance"]}')
        lines.append("<tr>" + "".join(f"<td>{escape(str(cell))}</td>" for cell in cells) + "</tr>")
    rows = "".join(lines) or '<tr><td colspan="5">暂无已发布镜像</td></tr>'
    firmware_lines = []
    for entry in store.firmware_entries():
        summary = json.loads(entry["summary"])
        published = datetime.fromisoformat(entry["published_at"]).astimezone()
        cells = (summary.get("name") or "—", burn_code(summary.get("checksum", 0)),
                 f'{summary.get("size", 0)} 字节', published.strftime("%Y-%m-%d %H:%M:%S"),
                 entry["downloads"])
        firmware_lines.append("<tr>" + "".join(f"<td>{escape(str(cell))}</td>" for cell in cells) + "</tr>")
    firmware_rows = "".join(firmware_lines) or '<tr><td colspan="5">暂无升级固件</td></tr>'
    folder_control = (
        '<form method="post" action="/local/open-folder"><button type="submit">打开文件夹</button></form>'
        if open_folder_supported else '<p>可复制上方路径，在服务所在机器上访问。</p>'
    )
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>本机镜像库 · NX Writer</title><style>
body{{font:16px/1.6 system-ui,sans-serif;color:#182535;background:#f3f6f8;margin:0}}
main{{max-width:64rem;margin:3rem auto;padding:0 1rem}}section{{background:white;padding:1.4rem;border-radius:.65rem;margin:1rem 0}}
h1,h2,p,form{{margin:0 0 .65rem}}h2{{font-size:1.15rem}}code{{overflow-wrap:anywhere}}
button{{background:#145d75;color:white;border:0;border-radius:.35rem;padding:.55rem 1rem;font:inherit;cursor:pointer}}
.table{{overflow-x:auto}}table{{border-collapse:collapse;width:100%}}th,td{{text-align:left;border-bottom:1px solid #dce3e8;padding:.55rem}}
</style></head><body><main><h1>本机镜像库</h1>
<section><h2>存储文件夹</h2><p><code>{escape(str(store.path.parent.resolve()))}</code></p>
{folder_control}
<p>已发布的固件保存在 images.sqlite3 数据库里。</p></section>
<section><h2>已发布镜像（{len(lines)}）</h2><p>查看此列表不会扣减领取次数。</p><div class="table">
<table><thead><tr><th>镜像号</th><th>主程序</th><th>说明</th><th>发布时间（本机）</th><th>已领取 / 允许</th></tr></thead>
<tbody>{rows}</tbody></table></div></section>
<section><h2>烧录器升级固件（{len(firmware_lines)}）</h2><p>按提取码区分，同一提取码重新上传会覆盖原固件。</p>
<div class="table"><table><thead><tr><th>文件名</th><th>烧录码</th><th>大小</th><th>上传时间（本机）</th><th>已下载</th></tr></thead>
<tbody>{firmware_rows}</tbody></table></div></section></main></body></html>""".encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *args):
        # 包括无效路径在内，均不记录请求内容、密钥或提取码。
        pass

    def send_json(self, status, message):
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _require_local_browser(self):
        port = self.server.server_port
        hosts = self.headers.get_all("Host", [])
        local_names = (LOOPBACK, "localhost")
        allowed = {f"{name}:{port}" for name in local_names}
        if port == 80:
            allowed.update(local_names)
        if (not ipaddress.ip_address(self.address_string()).is_loopback or len(hosts) != 1
                or hosts[0] not in allowed
                or "Forwarded" in self.headers or "X-Forwarded-For" in self.headers):
            raise Rejected(403, "此页面仅允许发布电脑本机访问")
        return "http://" + hosts[0]

    def do_GET(self):
        if self.path == "/":
            try:
                self._require_local_browser()
                page = _home_page(self.server.store, self.server.open_folder_supported)
            except Rejected as exc:
                self.send_json(exc.status, {"error": str(exc)})
                return
            except (sqlite3.Error, ValueError, TypeError):
                self.send_json(503, {"error": "暂时无法读取镜像列表"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                             "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        elif self.path == "/health":
            self.send_json(200, {"status": "ok"})
        else:
            self.send_json(404, {"error": "未知的镜像服务接口"})

    def _open_folder(self):
        if not self.server.open_folder_supported:
            raise Rejected(404, "请在服务所在机器上访问首页显示的目录")
        origin = self._require_local_browser()
        if (self.headers.get_all("Origin", []) != [origin] or
                self.headers.get_all("Sec-Fetch-Site", []) not in ([], ["same-origin"])):
            raise Rejected(403, "请从本机镜像库页面打开文件夹")
        if ("Transfer-Encoding" in self.headers or
                self.headers.get_all("Content-Length", []) not in ([], ["0"])):
            raise Rejected(400, "打开文件夹不接受参数")
        try:
            os.startfile(self.server.store.path.parent.resolve())
        except (OSError, AttributeError):
            raise Rejected(503, "无法打开资源管理器，请将首页显示的目录复制到资源管理器") from None
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def read_json(self, maximum):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
            raise Rejected(400, "请求必须指定唯一的内容长度")
        if not lengths[0].isascii() or not lengths[0].isdigit():
            raise Rejected(400, "内容长度无效")
        length = int(lengths[0])
        if length > maximum:
            raise Rejected(413, "请求超过长度上限")
        if self.headers.get_content_type() != "application/json":
            raise Rejected(415, "请求需要使用 application/json")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise Rejected(400, "请求内容不完整")
        fields = json.loads(raw.decode("utf-8"))
        if not isinstance(fields, dict):
            raise Rejected(400, "请求格式无效")
        return fields

    def _image_request(self, action, publish):
        request = self.read_json(MAX_JSON_BYTES if publish else 4096)
        slot = request.get("slot")
        if type(slot) is not int or not 0 <= slot < 100:
            raise Rejected(400, "镜像号必须在 000 至 099 之间")
        code = _code_bytes(request.get("code"))
        if publish:
            if hmac.compare_digest(b"Bearer " + code, self.server.publisher_auth):
                raise Rejected(400, "提取码和发布密钥必须不同")
            return self.server.store.publish(slot, code, request)
        if action == "query":
            if set(request) != {"slot", "code"}:
                raise Rejected(400, "镜像查询字段无效")
            return self.server.store.retrieve(slot, code)
        if set(request) != {"slot", "code", "revision"}:
            raise Rejected(400, "镜像领取字段无效")
        revision = request["revision"]
        revision_bytes(revision)
        return self.server.store.retrieve(slot, code, revision)

    def do_POST(self):
        try:
            if self.path == "/local/open-folder":
                self._open_folder()
                return
            version, _, action = self.path.removeprefix("/").partition("/")
            if version in ("v1", "v2", "v3", "v4") and action in IMAGE_ACTIONS:
                raise Rejected(409, "镜像接口已升级，请更新 NX Writer 或镜像提取客户端")
            if version != PROTOCOL_VERSION or action not in IMAGE_ACTIONS + FIRMWARE_ACTIONS:
                raise Rejected(404, "未知的镜像服务接口")
            publish = action in ("publish", "firmware-publish")
            firmware = action in FIRMWARE_ACTIONS
            if publish:
                if not allows_http_publish(self.address_string()):
                    raise Rejected(403, "仅允许本机、局域网 IP 或本机 HTTPS 反向代理发布")
                bearer = self.headers.get("Authorization", "").encode("latin-1")
                if not hmac.compare_digest(bearer, self.server.publisher_auth):
                    raise Rejected(403, "发布密钥缺失或错误")
            if firmware:
                request = self.read_json(FIRMWARE_JSON_BYTES if publish else 4096)
                code = _code_bytes(request.get("code"))
                if publish:
                    if hmac.compare_digest(b"Bearer " + code, self.server.publisher_auth):
                        raise Rejected(400, "提取码和发布密钥必须不同")
                    result = self.server.store.publish_firmware(code, request)
                else:
                    if set(request) != {"code"}:
                        raise Rejected(400, "升级固件下载字段无效")
                    result = self.server.store.download_firmware(code)
            else:
                result = self._image_request(action, publish)
            status = 200
        except Rejected as exc:
            status, result = exc.status, {"error": str(exc)}
        except (TypeError, ValueError, KeyError, OverflowError, RecursionError):
            status, result = 400, {"error": "请求或镜像包校验失败"}
        except sqlite3.Error:
            status, result = 503, {"error": "镜像数据库暂时不可用"}
        except TimeoutError:
            status, result = 408, {"error": "接收请求超时"}
        try:
            self.send_json(status, result)
        except (ConnectionError, TimeoutError):
            pass


class MirrorServer(ThreadingHTTPServer):
    # Winsock SO_REUSEADDR can allow another process to bind a live port.
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False
    daemon_threads = False
    timeout = 0.1
    open_folder_supported = os.name == "nt"

    def __init__(self, address):
        self._clients = set()
        self._lock = threading.Lock()
        super().__init__(address, Handler, bind_and_activate=False)

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            host, port = self.server_address
            if host != "0.0.0.0" and port:
                # Check for a wildcard listener before binding a specific interface.
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    probe.bind(("0.0.0.0", port))
        super().server_bind()

    def get_request(self):
        conn, address = super().get_request()
        with self._lock:
            self._clients.add(conn)
        return conn, address

    def close_request(self, request):
        with self._lock:
            self._clients.discard(request)
        super().close_request(request)

    def finish_request(self, request, client_address):
        try:
            super().finish_request(request, client_address)
        except ConnectionError:
            pass  # A client disconnected, or shutdown interrupted a partial request.

    def server_close(self):
        with self._lock:
            for conn in self._clients:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        super().server_close()


def create_server(host, port, db_path, publisher_key):
    validate_publisher_key(publisher_key)
    server = MirrorServer((host, port))
    try:
        server.server_bind()
        server.store = ImageStore(db_path)
        server.publisher_auth = ("Bearer " + publisher_key).encode("ascii")
        server.server_activate()
    except BaseException:
        server.server_close()
        raise
    return server


def load_or_create_key(path):
    path = Path(path)
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, staging = tempfile.mkstemp(prefix=".publisher-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as output:
                output.write(secrets.token_urlsafe(32) + "\n")
                output.flush()
                os.fsync(output.fileno())
            # 完整写出后才发布。并行启动只能成功创建一次。
            if os.name == "nt":
                os.rename(staging, path)
            else:
                os.link(staging, path)
        except FileExistsError:
            pass
        finally:
            Path(staging).unlink(missing_ok=True)
    key = path.read_text(encoding="ascii").rstrip("\r\n")
    validate_publisher_key(key)
    return key


def default_data_dir():
    if os.name == "nt":
        return DEFAULT_KEY_PATH.parent
    xdg_data_home = Path(os.environ.get("XDG_DATA_HOME", ""))
    if not xdg_data_home.is_absolute():
        xdg_data_home = Path.home() / ".local" / "share"
    return xdg_data_home / "nx-writer" / "service"


def main(argv=None):
    parser = argparse.ArgumentParser(description="镜像服务（HTTP / SQLite）")
    parser.add_argument("--host", type=ipaddress.IPv4Address, default=LOOPBACK,
                        help="监听 IPv4 地址，默认 127.0.0.1，0.0.0.0 监听所有 IPv4 接口")
    parser.add_argument("--port", type=int, default=SERVICE_PORT, help="监听端口，默认 8765")
    parser.add_argument("--data-dir", type=Path,
                        help="本地密钥和数据库目录")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("监听端口必须在 0 至 65535 之间")
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    try:
        data_dir = (args.data_dir or default_data_dir()).expanduser().resolve()
        key_path = data_dir / "publisher.key"
        key = load_or_create_key(key_path)
        with create_server(str(args.host), args.port, data_dir / "images.sqlite3", key) as server:
            previous_handler = signal.signal(signal.SIGTERM, stop) if os.name == "posix" else None
            try:
                print(f"镜像服务监听 http://{args.host}:{server.server_port}  (Ctrl+C 结束)", flush=True)
                print(f"发布密钥文件 {key_path}", flush=True)
                while not stopping:
                    server.handle_request()
            finally:
                if previous_handler is not None:
                    signal.signal(signal.SIGTERM, previous_handler)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"镜像服务无法启动（{exc}）\n")


if __name__ == "__main__":
    main()
