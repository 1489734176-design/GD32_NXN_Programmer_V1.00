"""Pair an NX bootloader and package authenticated USB app updates."""
import argparse
from binascii import crc32
import hmac
import os
from pathlib import Path
import secrets
import struct
from tempfile import NamedTemporaryFile

from publisher_secret import (
    BOOT_MARKER,
    FLEET_RECORD_OFFSET,
    KEY_SIZE,
    _boot_record,
    _valid_key,
    read_paired_bootloader,
)


UPGRADE_MARKER = b"NXBL-USB-UPD1\0"
UPGRADE_KEY_OFFSET = 0xBF40
UPGRADE_KEY_MAGIC = b"NXUPKEY1"

APP_START = 0x0800C000
APP_LIMIT = 0x30000
PAGE_BYTES = 2048
TAG_BYTES = 16
UPDATE_MAGIC = b"NXUPD1\0\0"
UPDATE_HEADER = struct.Struct("<8sI16s")
UPDATE_DOMAIN = b"NX-USB-APP-v1"


def _new_key(exclude=None):
    key = secrets.token_bytes(KEY_SIZE)
    while not _valid_key(key) or key == exclude:
        key = secrets.token_bytes(KEY_SIZE)
    return key


def _upgrade_key_record(key):
    body = UPGRADE_KEY_MAGIC + key
    record = body + struct.pack("<I", crc32(body))
    return record.ljust(FLEET_RECORD_OFFSET - UPGRADE_KEY_OFFSET, b"\xff")


def _read_upgrade_key(boot, image_key):
    if UPGRADE_MARKER not in boot[:UPGRADE_KEY_OFFSET]:
        raise ValueError("Paired bootloader does not support authenticated USB updates")
    record = boot[UPGRADE_KEY_OFFSET:FLEET_RECORD_OFFSET]
    start = len(UPGRADE_KEY_MAGIC)
    key = record[start:start + KEY_SIZE]
    if not _valid_key(key) or key == image_key or record != _upgrade_key_record(key):
        raise ValueError("Invalid USB upgrade key record in paired bootloader")
    return key


def pair_bootloader(template: bytes, previous_path: Path | str | None = None) -> bytes:
    """Pair a USB-capable template, carrying forward any previous fleet keys."""
    if (len(template) > UPGRADE_KEY_OFFSET or BOOT_MARKER not in template
            or UPGRADE_MARKER not in template):
        raise ValueError("Expected an NX USB upgrade bootloader template with space for both key records")

    if previous_path is None:
        image_key = _new_key()
        upgrade_key = _new_key(exclude=image_key)
    else:
        previous, image_key = read_paired_bootloader(previous_path)
        if UPGRADE_MARKER in previous[:UPGRADE_KEY_OFFSET]:
            upgrade_key = _read_upgrade_key(previous, image_key)
        else:
            upgrade_key = _new_key(exclude=image_key)

    prefix = template.ljust(UPGRADE_KEY_OFFSET, b"\xff") + _upgrade_key_record(upgrade_key)
    return prefix + _boot_record(prefix, image_key)


def _make_update(app, upgrade_key):
    if not 8 <= len(app) <= APP_LIMIT:
        raise ValueError(f"Programmer application size must be from 8 to {APP_LIMIT} bytes")
    stack, reset = struct.unpack_from("<II", app)
    if not 0x20000000 < stack <= 0x2000C000 or stack & 7:
        raise ValueError("Programmer application has an invalid stack pointer")
    if not reset & 1 or not APP_START <= (reset & ~1) <= APP_START + len(app) - 2:
        raise ValueError("Programmer application reset vector must point to Thumb code in the application")

    header = UPDATE_HEADER.pack(UPDATE_MAGIC, len(app), secrets.token_bytes(16))
    update = bytearray(header)
    for offset in range(0, len(app), PAGE_BYTES):
        page = app[offset:offset + PAGE_BYTES]
        index = struct.pack("<I", offset // PAGE_BYTES)
        tag = hmac.digest(upgrade_key, UPDATE_DOMAIN + header + index + page, "sha256")
        update.extend(page)
        update.extend(tag[:TAG_BYTES])
    return bytes(update)


def _read_bounded(path, max_bytes):
    with path.open("rb") as stream:
        return stream.read(max_bytes + 1)


def _check_output_path(output, *inputs):
    for source in inputs:
        if output.resolve() == source.resolve():
            raise ValueError("Output must be different from each input file")
        try:
            same_file = output.samefile(source)
        except FileNotFoundError:
            continue
        if same_file:
            raise ValueError("Output must be different from each input file")


def _write_atomic(path, contents):
    staged_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as staged:
            staged_path = Path(staged.name)
            staged.write(contents)
            staged.flush()
            os.fsync(staged.fileno())
        if staged_path.read_bytes() != contents:
            raise OSError("Could not verify the staged output")
        staged_path.replace(path)
    finally:
        if staged_path is not None:
            staged_path.unlink(missing_ok=True)


def _run_pair(args):
    inputs = [args.template]
    if args.previous_bootloader is not None:
        inputs.append(args.previous_bootloader)
    _check_output_path(args.output, *inputs)
    template = _read_bounded(args.template, UPGRADE_KEY_OFFSET)
    contents = pair_bootloader(template, args.previous_bootloader)
    _write_atomic(args.output, contents)
    print(f"Wrote private paired bootloader to {args.output}")


def _run_pack(args):
    _check_output_path(args.output, args.bootloader, args.app)
    boot, image_key = read_paired_bootloader(args.bootloader)
    upgrade_key = _read_upgrade_key(boot, image_key)
    app = _read_bounded(args.app, APP_LIMIT)
    contents = _make_update(app, upgrade_key)
    _write_atomic(args.output, contents)
    print(f"Wrote authenticated USB update to {args.output} ({len(contents)} bytes)")


def _path_arg(value):
    return Path(value).expanduser()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pair = commands.add_parser("pair", help="Create a private factory bootloader from a Keil build")
    pair.add_argument("--template", type=_path_arg, required=True, help="Unpaired bootloader binary")
    pair.add_argument("--previous-bootloader", type=_path_arg, help="Private bootloader to carry forward the fleet keys")
    pair.add_argument("--output", type=_path_arg, required=True, help="Output private bootloader binary")
    pair.set_defaults(run=_run_pair)
    pack = commands.add_parser("pack", help="Create a distributable USB update package")
    pack.add_argument("--bootloader", type=_path_arg, required=True, help="Private paired bootloader")
    pack.add_argument("--app", type=_path_arg, required=True, help="Keil programmer application binary")
    pack.add_argument("--output", type=_path_arg, required=True, help="Output DAPlink.upd package")
    pack.set_defaults(run=_run_pack)
    args = parser.parse_args()
    try:
        args.run(args)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
