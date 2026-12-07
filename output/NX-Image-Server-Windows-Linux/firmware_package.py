"""Sealed programmer-firmware packages shared by NX Writer, the server and the client.

The package is one NXS4 sealed asset (same cipher and tags as image assets) with
slot FIRMWARE_SLOT and role FIRMWARE_ROLE, so its derived keys never match an
image asset. This module holds no key material: the publisher checks the plain
DAPlink.bin layout here, everyone else only checks the public ciphertext layout.
"""
from hashlib import sha256
import re
import struct

from image_tool import sum32
from sealed_image import SEALED_HEADER, SEALED_MAGIC, SEALED_SUITE, revision_bytes, sealed_size


FIRMWARE_SLOT = 0xFE
FIRMWARE_ROLE = 4
APP_START = 0x0800C000
APP_LIMIT = 0x30000
RAM_START = 0x20000000
RAM_END = 0x2000C000
MIN_APP_BYTES = 8
MAX_PACKAGE_BYTES = sealed_size(APP_LIMIT)
MAX_JSON_BYTES = 4 * ((MAX_PACKAGE_BYTES + 2) // 3) + 16384
NAME_LIMIT = 64
SUMMARY_FIELDS = frozenset(
    ("name", "size", "checksum", "revision", "sealed_suite", "sealed_size", "sealed_sha256"))

# The log message shown whenever no programmer can accept an upgrade.
DEVICE_HINT = ("请检查编程器设备是否已经接入且处于主界面，或者是编程器断电时按着SW2键再插上USB线进入的界面"
               "（长按SW2然后再按复位按键进入的升级界面）")


def burn_code(checksum):
    """Format the 烧录码 (byte-sum SUM32 of DAPlink.bin) as eight hex digits."""
    return f"{checksum:08X}"


def check_app_binary(data):
    """Return the SUM32 of a programmer application, rejecting other binaries."""
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("烧录器固件必须是字节数据")
    if not MIN_APP_BYTES <= len(data) <= APP_LIMIT:
        raise ValueError(f"烧录器固件大小应为 {MIN_APP_BYTES} 至 {APP_LIMIT} 字节，当前 {len(data)} 字节")
    stack, reset = struct.unpack_from("<II", data)
    if not RAM_START < stack <= RAM_END or stack & 7:
        raise ValueError("这不是烧录器主程序：栈指针不在烧录器 RAM 范围内")
    entry = reset & ~1
    if not reset & 1 or not APP_START <= entry < APP_START + len(data):
        raise ValueError("这不是烧录器主程序：复位向量不在 0x0800C000 起的主程序区，"
                         "请选择 Keil 生成的 DAPlink.bin")
    return sum32(data)


def display_name(name):
    """Keep only the base file name, as printable text of at most NAME_LIMIT characters."""
    if not isinstance(name, str):
        raise ValueError("固件文件名无效")
    base = re.split(r"[\\/]", name)[-1].strip()
    if not base or len(base) > NAME_LIMIT or not base.isprintable():
        raise ValueError(f"固件文件名需为 1 至 {NAME_LIMIT} 个可打印字符")
    return base


def _integer(value, low, high, what):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{what}无效")
    return value


def validate_summary(summary):
    """Check the public description that travels with a sealed firmware package."""
    if not isinstance(summary, dict) or set(summary) != SUMMARY_FIELDS:
        raise ValueError("升级固件清单字段不完整或含有多余字段")
    display_name(summary["name"])
    size = _integer(summary["size"], MIN_APP_BYTES, APP_LIMIT, "升级固件大小")
    _integer(summary["checksum"], 0, 0xFFFFFFFF, "烧录码")
    revision_bytes(summary["revision"])
    if summary["sealed_suite"] != SEALED_SUITE:
        raise ValueError("升级固件的密封版本不受支持，请更新 NX Writer 后重新上传")
    if summary["sealed_size"] != sealed_size(size):
        raise ValueError("升级固件的密文长度与清单不一致")
    digest = summary["sealed_sha256"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("升级固件的密文摘要无效")
    return summary


def check_package(package, summary):
    """Check a sealed firmware package against its summary. Returns the package bytes."""
    validate_summary(summary)
    if not isinstance(package, (bytes, bytearray)) or len(package) != summary["sealed_size"]:
        raise ValueError("升级固件密文长度不一致")
    package = bytes(package)
    expected = (SEALED_MAGIC, revision_bytes(summary["revision"]), FIRMWARE_SLOT, FIRMWARE_ROLE,
                summary["size"])
    if SEALED_HEADER.unpack_from(package) != expected:
        raise ValueError("升级固件密文头与清单不一致")
    if sha256(package).hexdigest() != summary["sealed_sha256"]:
        raise ValueError("升级固件密文摘要校验失败")
    return package
