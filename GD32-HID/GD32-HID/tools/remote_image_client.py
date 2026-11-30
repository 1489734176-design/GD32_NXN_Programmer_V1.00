"""本地镜像服务的同步客户端。每次 claim 只发送一个请求。"""
import base64
import http.client
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from remote_image import MAX_PACKAGE_BYTES, RemoteImage, validate_summary


DEFAULT_URL = "http://127.0.0.1:8765"
DEFAULT_KEY_PATH = Path(__file__).resolve().parent / ".remote_image_service" / "publisher.key"
MAX_JSON_BYTES = 4 * ((MAX_PACKAGE_BYTES + 2) // 3) + 16384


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


def validate_publisher_key(key):
    if not isinstance(key, str) or not key.strip() or not key.isascii() or not key.isprintable():
        raise ValueError("发布密钥必须为非空的可打印 ASCII 字符")


def _response_error(action, detail):
    if action == "claim":
        return ClaimOutcomeUnknown(f"领取结果未能确认，可能已扣次。请先查询剩余次数。{detail}")
    return RemoteImageError(detail)


def _check_info(info, slot):
    if not isinstance(info, dict) or type(info.get("slot")) is not int or info["slot"] != slot:
        raise ValueError("服务返回的镜像号不匹配")
    validate_summary(info)
    if not all(isinstance(info.get(key), str) and info[key] for key in ("revision", "published_at")):
        raise ValueError("服务未返回发布版本或时间")
    if not all(type(info.get(key)) is int for key in ("limit", "used", "remaining")):
        raise ValueError("领取次数格式错误")
    if (info["limit"] < 1 or not 0 <= info["used"] <= info["limit"]
            or info["remaining"] != info["limit"] - info["used"]):
        raise ValueError("服务返回的领取次数不一致")
    return info


class RemoteImageClient:
    def __init__(self, url=DEFAULT_URL, publisher_key=""):
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.query or parts.fragment):
            raise ValueError("请输入有效的 HTTP 或 HTTPS 镜像服务地址")
        if publisher_key != "":
            validate_publisher_key(publisher_key)
        self.url = url.rstrip("/")
        self.publisher_key = publisher_key
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _request(self, action, payload):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if action == "publish" and self.publisher_key:
            headers["Authorization"] = "Bearer " + self.publisher_key
        request = Request(self.url + "/v1/" + action, method="POST", headers=headers,
                          data=json.dumps(payload, ensure_ascii=True).encode("ascii"))
        try:
            with self._opener.open(request, timeout=15) as response:
                raw = response.read(MAX_JSON_BYTES + 1)
                if len(raw) > MAX_JSON_BYTES:
                    raise ValueError("服务响应超过长度上限")
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise ValueError("服务响应格式错误")
                _check_info(message.get("info"), payload["slot"])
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

    def publish(self, image, code, limit):
        package = base64.b64encode(image.encode()).decode("ascii")
        return self._request("publish", {"slot": image.slot, "code": code,
                                         "limit": limit, "package": package})["info"]

    def query(self, slot, code):
        return self._request("query", {"slot": slot, "code": code})["info"]

    def claim(self, slot, code, revision):
        message = self._request("claim", {"slot": slot, "code": code, "revision": revision})
        info = message["info"]
        try:
            image = RemoteImage.decode(base64.b64decode(message["package"], validate=True))
            if info["revision"] != revision or any(info.get(k) != v for k, v in image.summary().items()):
                raise ValueError("收到的镜像或版本与领取信息不一致")
        except (KeyError, TypeError, ValueError) as exc:
            raise _response_error("claim", f"镜像包校验失败（{exc}）") from exc
        return image, info
