"""Load the private sealing key paired with the programmer bootloader."""
from binascii import crc32
from hashlib import sha256
import os
from pathlib import Path
import secrets
import sys


BOOT_MARKER = b"NXBL-FLEET-v1\0"
BOOT_REGION_SIZE = 0xC000
FLEET_RECORD_OFFSET = 0xBF80
FLEET_RECORD_MAGIC = b"NXFLEET1"
KEY_SIZE = 32


def _valid_key(key):
    return isinstance(key, bytes) and len(key) == KEY_SIZE and len(set(key)) > 1


def _boot_record(prefix, key):
    body = FLEET_RECORD_MAGIC + key + sha256(prefix).digest()
    record = body + crc32(body).to_bytes(4, "little")
    return record.ljust(BOOT_REGION_SIZE - FLEET_RECORD_OFFSET, b"\xff")


def pair_bootloader(template, *, key=None):
    """Fill the reserved record using a new or existing image key."""
    if len(template) > FLEET_RECORD_OFFSET or BOOT_MARKER not in template:
        raise ValueError("Expected an unpaired NX bootloader template with a reserved key slot")
    if key is None:
        key = secrets.token_bytes(KEY_SIZE)
        while not _valid_key(key):
            key = secrets.token_bytes(KEY_SIZE)
    elif not _valid_key(key):
        raise ValueError("Invalid image key in paired bootloader")
    prefix = template.ljust(FLEET_RECORD_OFFSET, b"\xff")
    return prefix + _boot_record(prefix, key), key


def read_paired_bootloader(path):
    """Return a validated private bootloader image and its embedded key."""
    with Path(path).expanduser().open("rb") as stream:
        boot = stream.read(BOOT_REGION_SIZE + 1)
    prefix, record = boot[:FLEET_RECORD_OFFSET], boot[FLEET_RECORD_OFFSET:]
    key = record[len(FLEET_RECORD_MAGIC):len(FLEET_RECORD_MAGIC) + KEY_SIZE]
    if (len(boot) != BOOT_REGION_SIZE or BOOT_MARKER not in prefix or not _valid_key(key)
            or record != _boot_record(prefix, key)):
        raise ValueError("Invalid paired NX bootloader")
    return boot, key


def load_sealing_key():
    if getattr(sys, "frozen", False):
        try:
            from _nx_release_seal import SEALING_KEY
        except ImportError:
            raise ValueError("NX-Writer was built without its sealing key") from None
        if not _valid_key(SEALING_KEY):
            raise ValueError("NX-Writer has an invalid sealing key")
        return SEALING_KEY
    path = os.environ.get("NX_PUBLISHER_BOOTLOADER")
    if not path:
        raise ValueError("Set NX_PUBLISHER_BOOTLOADER to the paired bootloader when running from source")
    return read_paired_bootloader(path)[1]
