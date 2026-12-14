"""Authenticated, in-memory NX Writer resources. No filesystem fallback in a release."""
import base64
import json
from pathlib import Path
import secrets
import sys

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b'NXASSET1'
MAX_BYTES = 16 * 1024 * 1024


def _cipher(key):
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError('Invalid resource key')
    return AESGCM(key)


def pack_resources(files, key, edition):
    payload = {name: base64.b64encode(data).decode('ascii') for name, data in files.items()}
    raw = json.dumps(payload, separators=(',', ':'), sort_keys=True).encode('ascii')
    nonce = secrets.token_bytes(12)
    encrypted = _cipher(key).encrypt(nonce, raw, MAGIC + edition.encode('ascii'))
    result = MAGIC + nonce + encrypted
    if len(result) > MAX_BYTES:
        raise ValueError('Resource package too large')
    return result


def unpack_resources(raw, key, edition):
    try:
        if not raw.startswith(MAGIC) or not 36 < len(raw) <= MAX_BYTES:
            raise ValueError()
        payload = _cipher(key).decrypt(raw[8:20], raw[20:], MAGIC + edition.encode('ascii'))
        values = json.loads(payload)
        if not isinstance(values, dict) or not values:
            raise ValueError()
        return {name: base64.b64decode(value, validate=True) for name, value in values.items()}
    except (InvalidTag, TypeError, ValueError):
        raise ValueError('NX Writer 内置资源校验失败，请重新获取完整安装包。') from None


def read_resource(name):
    from _nx_asset_key import resource_key, EDITION
    with (Path(sys._MEIPASS) / 'nx.assets').open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    resources = unpack_resources(raw, resource_key(), EDITION)
    if not resources.get(name):
        raise ValueError('NX Writer 内置资源缺失，请重新获取完整安装包。')
    return resources[name]
