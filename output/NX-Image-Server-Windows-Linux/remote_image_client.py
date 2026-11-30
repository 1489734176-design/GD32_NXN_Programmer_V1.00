"""Publishing extends the query/claim client; never included in the customer EXE."""
import base64
import os
import sys
from pathlib import Path
from image_reader import (ClaimOutcomeUnknown, DEFAULT_URL, ImageReader, MAX_JSON_BYTES,
                          RemoteImageError, RemoteImageRejected)

_SERVICE_DIR = (Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'NX Writer' / 'service'
                if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent / '.remote_image_service')
DEFAULT_KEY_PATH = _SERVICE_DIR / 'publisher.key'


def validate_publisher_key(key):
    if not isinstance(key, str) or not key.strip() or not key.isascii() or not key.isprintable():
        raise ValueError("发布密钥必须为非空的可打印 ASCII 字符")


class RemoteImageClient(ImageReader):
    def __init__(self, url=DEFAULT_URL, publisher_key=''):
        super().__init__(url)
        if publisher_key != '':
            validate_publisher_key(publisher_key)
        self.publisher_key = publisher_key

    def publish(self, image, code, limit):
        package = base64.b64encode(image.encode()).decode("ascii")
        headers = {'Authorization': 'Bearer ' + self.publisher_key} if self.publisher_key else {}
        payload = {'slot': image.slot, 'code': code, 'limit': limit, 'package': package}
        return self._request('publish', payload, headers)['info']
