"""本机镜像发布服务。运行 python remote_image_server.py 启动。"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from remote_image import MAX_PACKAGE_BYTES, RemoteImage
from remote_image_client import DEFAULT_KEY_PATH, MAX_JSON_BYTES, validate_publisher_key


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


def _info(summary, revision, published_at, limit, used):
    return dict(summary, revision=revision, published_at=published_at,
                limit=limit, used=used, remaining=limit - used)


class ImageStore:
    def __init__(self, db_path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS images (
                slot INTEGER PRIMARY KEY CHECK (slot BETWEEN 0 AND 99),
                revision TEXT NOT NULL, published_at TEXT NOT NULL, code_hash BLOB NOT NULL,
                allowance INTEGER NOT NULL CHECK (allowance > 0),
                used INTEGER NOT NULL CHECK (used BETWEEN 0 AND allowance),
                summary TEXT NOT NULL, package BLOB NOT NULL)""")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def publish(self, slot, code, request):
        limit = request.get("limit")
        if type(limit) is not int or not 1 <= limit <= 2147483647:
            raise Rejected(400, "领取次数必须是 1 至 2147483647 的整数")
        encoded = request.get("package")
        if not isinstance(encoded, str):
            raise Rejected(400, "缺少镜像包")
        package = base64.b64decode(encoded, validate=True)
        if len(package) > MAX_PACKAGE_BYTES:
            raise Rejected(413, "镜像包超过长度上限")
        image = RemoteImage.decode(package)
        if image.slot != slot:
            raise Rejected(400, "上传的镜像号与镜像包不一致")
        summary = image.summary()
        revision = uuid4().hex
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
            used = row["used"]
            response = {}
            if claim:
                if row["revision"] != expected_revision:
                    raise Rejected(409, "发布版本已更新，请重新查询镜像")
                if used >= row["allowance"]:
                    raise Rejected(409, "镜像领取次数已用尽")
                package = db.execute("SELECT package FROM images WHERE slot = ?", (slot,)).fetchone()[0]
                used += 1
                db.execute("UPDATE images SET used = ? WHERE slot = ?", (used, slot))
                response["package"] = base64.b64encode(package).decode("ascii")
            response["info"] = _info(json.loads(row["summary"]), row["revision"], row["published_at"],
                                     row["allowance"], used)
        # SQLite 已提交。即使后续客户端断开，次数也保留。
        return response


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

    def do_GET(self):
        if self.path == "/health":
            self.send_json(200, {"status": "ok"})
        else:
            self.send_json(404, {"error": "未知的镜像服务接口"})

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

    def do_POST(self):
        try:
            if self.path not in ("/v1/publish", "/v1/query", "/v1/claim"):
                raise Rejected(404, "未知的镜像服务接口")
            publish = self.path == "/v1/publish"
            if publish:
                bearer = self.headers.get("Authorization", "").encode("latin-1")
                if not hmac.compare_digest(bearer, self.server.publisher_auth):
                    raise Rejected(403, "发布密钥缺失或错误")
            request = self.read_json(MAX_JSON_BYTES if publish else 4096)
            slot = request.get("slot")
            if type(slot) is not int or not 0 <= slot < 100:
                raise Rejected(400, "镜像号必须在 000 至 099 之间")
            code = _code_bytes(request.get("code"))
            if publish:
                if hmac.compare_digest(b"Bearer " + code, self.server.publisher_auth):
                    raise Rejected(400, "提取码和发布密钥必须不同")
                result = self.server.store.publish(slot, code, request)
            elif self.path == "/v1/query":
                result = self.server.store.retrieve(slot, code)
            else:
                revision = request.get("revision")
                if not isinstance(revision, str) or not revision:
                    raise Rejected(400, "领取前请先查询发布版本")
                result = self.server.store.retrieve(slot, code, revision)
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


def create_server(host, port, db_path, publisher_key):
    validate_publisher_key(publisher_key)
    store = ImageStore(db_path)
    server = ThreadingHTTPServer((host, port), Handler)
    server.store = store
    server.publisher_auth = ("Bearer " + publisher_key).encode("ascii")
    return server


def load_or_create_key(path):
    path = Path(path)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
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


def main():
    parser = argparse.ArgumentParser(description="本机镜像服务（HTTP / SQLite）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口，默认 8765")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_KEY_PATH.parent,
                        help="本地密钥和数据库目录")
    args = parser.parse_args()
    key_path = args.data_dir / "publisher.key"
    try:
        key = load_or_create_key(key_path)
        with create_server("127.0.0.1", args.port, args.data_dir / "images.sqlite3", key) as server:
            print(f"本地镜像服务 http://127.0.0.1:{server.server_port}  (Ctrl+C 结束)", flush=True)
            print(f"发布密钥文件 {key_path.resolve()}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"镜像服务无法启动（{exc}）\n")


if __name__ == "__main__":
    main()
