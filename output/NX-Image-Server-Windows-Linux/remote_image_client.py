"""Publishing extends the query/claim client; never included in the customer EXE."""
import base64
import ipaddress
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from image_reader import (ClaimOutcomeUnknown, DEFAULT_URL, FIRMWARE_JSON_BYTES, ImageReader,
                          MAX_JSON_BYTES, RemoteImageError, RemoteImageRejected,
                          check_firmware_message)

_SERVICE_DIR = (Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'NX Writer' / 'service'
                if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent / '.remote_image_service')
DEFAULT_KEY_PATH = _SERVICE_DIR / 'publisher.key'


def validate_publisher_key(key):
    if not isinstance(key, str) or not key.strip() or not key.isascii() or not key.isprintable():
        raise ValueError("发布密钥必须为非空的可打印 ASCII 字符")


def _is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class RemoteImageClient(ImageReader):
    def __init__(self, url=DEFAULT_URL, publisher_key='', *, sealing_key=None):
        super().__init__(url)
        if publisher_key != '':
            validate_publisher_key(publisher_key)
        self.publisher_key = publisher_key
        self._sealing_key = sealing_key

    def publish(self, image, code, limit):
        address = urlsplit(self.url)
        if address.scheme != "https" and not _is_loopback(address.hostname):
            raise ValueError("向远程服务发送发布密钥和提取码必须使用 HTTPS")
        from publisher_seal import seal_image

        sealing_key = self._sealing_key
        if sealing_key is None:
            from publisher_secret import load_sealing_key

            sealing_key = load_sealing_key()
        package, summary = seal_image(image, sealing_key, uuid4())
        headers = {'Authorization': 'Bearer ' + self.publisher_key} if self.publisher_key else {}
        payload = {'slot': image.slot, 'code': code, 'limit': limit, 'summary': summary,
                   'package': base64.b64encode(package).decode('ascii')}
        info = self._request('publish', payload, headers)['info']
        if any(info.get(name) != value for name, value in summary.items()) or info['limit'] != limit:
            raise RemoteImageError("服务返回的镜像信息与发布请求不一致")
        return info

    def publish_firmware(self, app, name, code):
        """Seal a programmer DAPlink.bin and publish it under this extraction code."""
        address = urlsplit(self.url)
        if address.scheme != "https" and not _is_loopback(address.hostname):
            raise ValueError("向远程服务发送发布密钥和提取码必须使用 HTTPS")
        from publisher_seal import seal_firmware

        sealing_key = self._sealing_key
        if sealing_key is None:
            from publisher_secret import load_sealing_key

            sealing_key = load_sealing_key()
        package, summary = seal_firmware(app, name, sealing_key, uuid4())
        headers = {'Authorization': 'Bearer ' + self.publisher_key} if self.publisher_key else {}
        payload = {'code': code, 'summary': summary,
                   'package': base64.b64encode(package).decode('ascii')}
        info = self._exchange('firmware-publish', payload, headers, FIRMWARE_JSON_BYTES,
                              check_firmware_message)['info']
        if any(info[name] != value for name, value in summary.items()):
            raise RemoteImageError("服务返回的升级固件信息与上传内容不一致")
        return info
