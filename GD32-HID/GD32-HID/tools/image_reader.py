"""本地镜像服务的同步客户端。每次 claim 只发送一个请求。"""
import base64
import http.client
import json

from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from firmware_package import MAX_JSON_BYTES as FIRMWARE_JSON_BYTES
from firmware_package import SUMMARY_FIELDS as FIRMWARE_SUMMARY_FIELDS
from firmware_package import check_package
from firmware_package import validate_summary as validate_firmware_summary
from remote_image import MAX_PACKAGE_BYTES, validate_summary
from sealed_image import (ASSET_ROLES, SEALED_HEADER, SEALED_SUITE, SEALED_TAG_BYTES,
                          SealedImage, revision_bytes, sealed_size)


DEFAULT_URL = "http://127.0.0.1:8765"
PROTOCOL_VERSION = "v5"

MAX_SEALED_BYTES = sealed_size(MAX_PACKAGE_BYTES) + (len(ASSET_ROLES) - 1) * (
    SEALED_HEADER.size + SEALED_TAG_BYTES)
MAX_JSON_BYTES = 4 * ((MAX_SEALED_BYTES + 2) // 3) + 16384


class RemoteImageError(RuntimeError):
    """查询或发布未能取得有效结果。"""


class RemoteImageRejected(RemoteImageError):
    """服务端明确拒绝了请求。"""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class ClaimOutcomeUnknown(RemoteImageError):
    """领取结果无法确认，服务端可能已经扣次。"""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        # 发布密钥和提取码仅发送到用户选择的服务。
        return None


def _response_error(action, detail):
    if action == "claim":
        return ClaimOutcomeUnknown(f"领取结果未能确认，可能已扣次。请先查询剩余次数。{detail}")
    return RemoteImageError(detail)


def _check_info(info, slot, action):
    if not isinstance(info, dict) or type(info.get("slot")) is not int or info["slot"] != slot:
        raise ValueError("服务返回的镜像号不匹配")
    sealed = info.get("sealed_suite") == SEALED_SUITE
    if not sealed and action != "query":
        raise ValueError("服务返回的密封镜像版本不受支持")
    validate_summary(info, require_digests=sealed)
    revision_bytes(info.get("revision"))
    if not isinstance(info.get("published_at"), str) or not info["published_at"]:
        raise ValueError("服务未返回发布版本或时间")
    if not all(type(info.get(key)) is int for key in ("limit", "used", "remaining")):
        raise ValueError("领取次数格式错误")
    if (info["limit"] < 1 or not 0 <= info["used"] <= info["limit"]
            or info["remaining"] != info["limit"] - info["used"]):
        raise ValueError("服务返回的领取次数不一致")
    return info


def normalize_url(value):
    url = value.strip().rstrip('/')
    parts = urlsplit(url)
    if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None
            or parts.port == 0 or parts.query or parts.fragment
            or any(c.isspace() or ord(c) < 32 or c == '\\' for c in url)):
        raise ValueError('请输入有效的 HTTP 或 HTTPS 服务地址，不含用户名、密码或查询参数')
    return url


class ImageReader:
    def __init__(self, url=DEFAULT_URL):
        self.url = normalize_url(url)
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _request(self, action, payload, extra_headers=None):
        return self._exchange(action, payload, extra_headers, MAX_JSON_BYTES,
                              lambda message: _check_info(message.get("info"), payload["slot"], action))

    def _exchange(self, action, payload, extra_headers, maximum, check):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        request = Request(f"{self.url}/{PROTOCOL_VERSION}/{action}", method="POST", headers=headers,
                          data=json.dumps(payload, ensure_ascii=True).encode("ascii"))
        try:
            with self._opener.open(request, timeout=15) as response:
                raw = response.read(maximum + 1)
                if len(raw) > maximum:
                    raise ValueError("服务响应超过长度上限")
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise ValueError("服务响应格式错误")
                check(message)
                return message
        except HTTPError as exc:
            with exc:
                detail = f"镜像服务返回 HTTP {exc.code}"
                try:
                    body = json.loads(exc.read(4096))
                    if isinstance(body, dict) and isinstance(body.get("error"), str):
                        detail = body["error"]
                except (OSError, http.client.HTTPException, ValueError, RecursionError):
                    pass
            if 400 <= exc.code < 500:
                raise RemoteImageRejected(exc.code, detail) from exc
            raise _response_error(action, detail) from exc
        except (OSError, http.client.HTTPException, ValueError, RecursionError) as exc:
            raise _response_error(action, f"连接或响应无效（{exc}）") from exc

    def query(self, slot, code):
        return self._request("query", {"slot": slot, "code": code})["info"]

    def claim(self, slot, code, revision):
        revision_bytes(revision)
        message = self._request("claim", {"slot": slot, "code": code, "revision": revision})
        info = message["info"]
        try:
            if info["revision"] != revision:
                raise ValueError("收到的版本与领取信息不一致")
            image = SealedImage.decode(base64.b64decode(message["package"], validate=True), info)
        except (KeyError, TypeError, ValueError) as exc:
            raise _response_error("claim", f"镜像包校验失败（{exc}）") from exc
        return image, info

    def download_firmware(self, code):
        """Fetch the sealed programmer firmware published under this extraction code."""
        message = self._exchange("firmware-download", {"code": code}, None,
                                 FIRMWARE_JSON_BYTES, check_firmware_message)
        info = message["info"]
        try:
            package = check_package(base64.b64decode(message["package"], validate=True),
                                    firmware_summary(info))
        except (KeyError, TypeError, ValueError) as exc:
            raise RemoteImageError(f"升级固件校验失败（{exc}）") from exc
        return package, info


def firmware_summary(info):
    return {name: info[name] for name in FIRMWARE_SUMMARY_FIELDS}


def check_firmware_message(message):
    """Check the public firmware record returned by publish and download."""
    info = message.get("info")
    if not isinstance(info, dict) or set(info) != FIRMWARE_SUMMARY_FIELDS | {"published_at", "downloads"}:
        raise ValueError("服务返回的升级固件信息字段无效")
    validate_firmware_summary(firmware_summary(info))
    if not isinstance(info["published_at"], str) or not info["published_at"]:
        raise ValueError("服务未返回升级固件的发布时间")
    if type(info["downloads"]) is not int or info["downloads"] < 0:
        raise ValueError("服务返回的下载次数无效")
    return info
