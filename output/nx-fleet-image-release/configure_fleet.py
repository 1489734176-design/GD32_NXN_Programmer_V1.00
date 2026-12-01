"""Configure one server key and one reusable NX bootloader for the entire fleet."""
import argparse
from binascii import crc32
from hashlib import sha256
import os
from pathlib import Path
import secrets
import tempfile


BOOT_MARKER = b"NXBL-FLEET-v1\0"
BOOT_REGION_SIZE = 0xC000
FLEET_RECORD_OFFSET = 0xBF80
FLEET_RECORD_MAGIC = b"NXFLEET1"
KEY_SIZE = 32


def publish_new(path, data):
    fd, temporary = tempfile.mkstemp(prefix=".nx-fleet-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        if os.name == "nt":
            os.rename(temporary, path)  # Windows rename refuses to overwrite.
        else:
            os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _load_or_create_key(path):
    if not path.exists():
        candidate = secrets.token_bytes(KEY_SIZE)
        while len(set(candidate)) < 2:
            candidate = secrets.token_bytes(KEY_SIZE)
        try:
            publish_new(path, candidate)
        except FileExistsError:
            pass  # Use the key already created by the other configuration run.
    with path.open("rb") as file:
        key = file.read(KEY_SIZE + 1)
    if len(key) != KEY_SIZE or len(set(key)) < 2:
        raise ValueError("fleet.key must contain 32 valid raw key bytes")
    return key


def configure(bootloader_template, data_dir, output_bootloader):
    template = bootloader_template.expanduser().resolve()
    data_dir = data_dir.expanduser().resolve()
    output = output_bootloader.expanduser().resolve()
    key_path = data_dir / "fleet.key"
    if output == template or output == key_path.resolve():
        raise ValueError("choose a separate output path for the configured bootloader")
    with template.open("rb") as file:
        boot = file.read(FLEET_RECORD_OFFSET + 1)
    if len(boot) > FLEET_RECORD_OFFSET or BOOT_MARKER not in boot:
        raise ValueError("use NX-Bootloader-Template.bin from the fleet release")
    if output.exists() and not key_path.exists():
        raise ValueError("the bootloader already exists but its fleet.key is missing")

    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = _load_or_create_key(key_path)
    prefix = boot.ljust(FLEET_RECORD_OFFSET, b"\xff")
    body = FLEET_RECORD_MAGIC + key + sha256(prefix).digest()
    record = body + crc32(body).to_bytes(4, "little")
    configured = (prefix + record).ljust(BOOT_REGION_SIZE, b"\xff")
    try:
        publish_new(output, configured)
    except FileExistsError:
        with output.open("rb") as file:
            previous = file.read(BOOT_REGION_SIZE + 1)
        if previous != configured:
            raise ValueError("the existing bootloader belongs to a different template or fleet key") from None
    return key_path, output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bootloader-template", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True, help="mirror server data directory")
    parser.add_argument("--output-bootloader", type=Path, required=True, help="private factory BIN path")
    args = parser.parse_args(argv)
    try:
        key_path, output = configure(args.bootloader_template, args.data_dir, args.output_bootloader)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Fleet configuration failed ({exc}).\n")
    print(f"Server fleet key: {key_path}")
    print(f"Shared factory bootloader: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
