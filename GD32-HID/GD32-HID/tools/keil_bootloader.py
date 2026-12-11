"""Generate the flashable bootloader as part of the Keil After Build sequence."""
import argparse
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from publisher_secret import BOOT_MARKER, BOOT_REGION_SIZE, pair_bootloader, read_paired_bootloader
from usb_upgrade import UPGRADE_KEY_OFFSET, UPGRADE_MARKER, pair_bootloader as pair_usb_bootloader


def find_key_source(output):
    configured = os.environ.get("NX_PUBLISHER_BOOTLOADER")
    if configured:
        return Path(configured).expanduser()
    # Both Keil targets use the factory target's existing pair. Never seed a
    # new build from a stale DAPlink-USBDISK.bin (it may belong to another fleet).
    factory = output.with_name("DAPlink.bin") if output.name.lower() == "daplink-usbdisk.bin" else output
    if factory.is_file() and factory.stat().st_size == BOOT_REGION_SIZE:
        return factory
    local = output.with_name("NX-Bootloader.bin")
    if local.is_file():
        return local
    root = Path(__file__).resolve().parents[3]
    return root / "output" / "nx-raw-usb-dev-release" / "工位" / local.name


def write_bootloader(template_path, output):
    with template_path.open("rb") as stream:
        template = stream.read(UPGRADE_KEY_OFFSET + 1)
    if not 8 <= len(template) <= UPGRADE_KEY_OFFSET:
        raise ValueError("Bootloader code does not fit before the reserved key records")

    source = find_key_source(output)
    if not source.is_file():
        raise FileNotFoundError("Place the existing paired NX-Bootloader.bin beside the Keil project "
                                "or set NX_PUBLISHER_BOOTLOADER to its path")
    if UPGRADE_MARKER in template:
        boot = pair_usb_bootloader(template, source)
    else:
        _, key = read_paired_bootloader(source)
        if BOOT_MARKER not in template:
            template += BOOT_MARKER
        boot, _ = pair_bootloader(template, key=key)

    with NamedTemporaryFile(dir=output.parent, prefix=f".{output.name}.", delete_on_close=False) as stream:
        stream.write(boot)
        stream.close()
        Path(stream.name).replace(output)
    print(f"Flashable bootloader: {output.name} ({len(boot)} bytes, existing image key reused)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        write_bootloader(args.template, args.output)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
