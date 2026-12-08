"""Seal remote image assets in the full NX Writer before publishing."""
import hashlib
import hmac
import struct

from image_tool import sum32
from sealed_image import (ASSET_ROLES, SEALED_BLOCK_BYTES, SEALED_HEADER, SEALED_MAGIC,
                          SEALED_OPT_PRESENT, SEALED_SUITE, SEALED_TAG_BYTES)


_CHACHA_CONSTANTS = struct.unpack("<4I", b"expand 32-byte k")
_CHACHA_BLOCK = struct.Struct("<16I")
_WORD_MASK = 0xFFFFFFFF


def _rotate(value, count):
    return ((value << count) | (value >> (32 - count))) & _WORD_MASK


def _quarter_round(words, a, b, c, d):
    words[a] = (words[a] + words[b]) & _WORD_MASK
    words[d] = _rotate(words[d] ^ words[a], 16)
    words[c] = (words[c] + words[d]) & _WORD_MASK
    words[b] = _rotate(words[b] ^ words[c], 12)
    words[a] = (words[a] + words[b]) & _WORD_MASK
    words[d] = _rotate(words[d] ^ words[a], 8)
    words[c] = (words[c] + words[d]) & _WORD_MASK
    words[b] = _rotate(words[b] ^ words[c], 7)


def _chacha20_block(key_words, counter):
    """RFC 8439 block with the protocol's fixed zero nonce."""
    initial = (*_CHACHA_CONSTANTS, *key_words, counter, 0, 0, 0)
    words = list(initial)
    for _ in range(10):
        _quarter_round(words, 0, 4, 8, 12)
        _quarter_round(words, 1, 5, 9, 13)
        _quarter_round(words, 2, 6, 10, 14)
        _quarter_round(words, 3, 7, 11, 15)
        _quarter_round(words, 0, 5, 10, 15)
        _quarter_round(words, 1, 6, 11, 12)
        _quarter_round(words, 2, 7, 8, 13)
        _quarter_round(words, 3, 4, 9, 14)
    return _CHACHA_BLOCK.pack(*((left + right) & _WORD_MASK for left, right in zip(words, initial)))


def _seal_asset(data, fleet_key, revision, slot, role):
    # RFC 5869 HKDF-SHA256. Each publication's random revision and role
    # derive separate encryption/MAC keys, so ChaCha20 can use a fixed nonce.
    context = b"NX sealed asset v4" + bytes((slot, role))
    prk = hmac.digest(revision, fleet_key, "sha256")
    encryption_key = hmac.digest(prk, context + b"\x01", "sha256")
    mac_key = hmac.digest(prk, encryption_key + context + b"\x02", "sha256")
    key_words = struct.unpack("<8I", encryption_key)
    header = SEALED_HEADER.pack(SEALED_MAGIC, revision, slot, role, len(data))
    output = bytearray(header)
    for offset in range(0, len(data), SEALED_BLOCK_BYTES):
        end = min(offset + SEALED_BLOCK_BYTES, len(data))
        stream = b"".join(_chacha20_block(key_words, pos // _CHACHA_BLOCK.size)
                          for pos in range(offset, end, _CHACHA_BLOCK.size))
        ciphertext = bytes(plain ^ mask for plain, mask in zip(data[offset:end], stream))
        block_index = struct.pack("<I", offset // SEALED_BLOCK_BYTES)
        tag = hmac.digest(mac_key, header + block_index + ciphertext, "sha256")
        output.extend(ciphertext)
        output.extend(tag[:SEALED_TAG_BYTES])
    return bytes(output)


def _check_sealing_key(sealing_key):
    if not isinstance(sealing_key, bytes) or len(sealing_key) != 32 or len(set(sealing_key)) == 1:
        raise ValueError("NX Writer 的镜像密封密钥无效，请使用出厂版本")


def seal_firmware(app, name, sealing_key, revision):
    """Seal a programmer DAPlink.bin with the image key; the Bootloader decrypts it."""
    from firmware_package import (FIRMWARE_ROLE, FIRMWARE_SLOT, check_app_binary,
                                  display_name)

    _check_sealing_key(sealing_key)
    checksum = check_app_binary(app)
    package = _seal_asset(bytes(app), sealing_key, revision.bytes, FIRMWARE_SLOT, FIRMWARE_ROLE)
    summary = {"name": display_name(name), "size": len(app), "checksum": checksum,
               "revision": revision.hex, "sealed_suite": SEALED_SUITE,
               "sealed_size": len(package), "sealed_sha256": hashlib.sha256(package).hexdigest()}
    return package, summary


def seal_image(image, sealing_key, revision):
    _check_sealing_key(sealing_key)
    summary = dict(image.summary(), revision=revision.hex, sealed_suite=SEALED_SUITE)
    # Authenticate the OPT policy along with the role on every asset.
    policy = SEALED_OPT_PRESENT if image.opt is not None else 0
    assets = []
    for name, role in ASSET_ROLES.items():
        data = getattr(image, name)
        if data is None:
            continue
        asset = _seal_asset(data, sealing_key, revision.bytes, image.slot, role | policy)
        summary[name + "_sha256"] = hashlib.sha256(asset).hexdigest()
        if name == "program":
            summary["checksum"] = sum32(asset)
        assets.append(asset)
    return b"".join(assets), summary
