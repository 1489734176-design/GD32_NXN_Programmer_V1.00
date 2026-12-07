"""Seal an application for manual USB recovery. Never export the private bootloader or its key."""
import argparse
from pathlib import Path
from uuid import uuid4

from firmware_package import check_package
from publisher_secret import read_paired_bootloader
from publisher_seal import seal_firmware
from windows_release.release_policy import check_factory_bootloader


def build(bootloader, application, destination):
    boot, key = read_paired_bootloader(bootloader)
    check_factory_bootloader(boot[:0xBF40])
    application = Path(application)
    sealed, summary = seal_firmware(application.read_bytes(), application.name, key, uuid4())
    check_package(sealed, summary)
    output = Path(destination) / 'update' / 'DAPlink.nxu'
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('xb') as stream:
        stream.write(sealed)
    check_package(output.read_bytes(), summary)
    print(f"Application SUM32 {summary['checksum']:08X}; sealed package {len(sealed)} bytes")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bootloader', type=Path, help='Paired production bootloader (read only)')
    parser.add_argument('application', type=Path, help='Application BIN')
    parser.add_argument('destination', type=Path, help='Local folder for sealed USB package')
    args = parser.parse_args()
    build(args.bootloader, args.application, args.destination)
