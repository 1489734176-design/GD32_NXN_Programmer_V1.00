"""Offline operator tool. Never include it or its private input in a desktop build."""
import argparse
from datetime import date
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
from uuid import uuid4

from license_core import (SIGN_DOMAIN, encode_license, fleet_code, machine_code, make_payload,
                          read_public_key, today_utc, verify_license)


def issue(private_key, public_key, machine, fleet, not_before, expires, destination, openssl):
    modulus = read_public_key(public_key)
    machine, fleet = machine.strip().upper(), fleet.strip().upper()
    payload = make_payload(machine, fleet, uuid4().hex, not_before, expires)
    if destination.suffix.lower() != '.nxlic' or destination.exists():
        raise ValueError('Choose a new .nxlic output file')
    # The temp file holds only license claims, not key material. Leave stdin alone
    # so OpenSSL can prompt on the issuer's terminal for an encrypted key.
    with tempfile.TemporaryDirectory(prefix='nx-license-') as scratch:
        message = Path(scratch) / 'claims'
        message.write_bytes(SIGN_DOMAIN + payload)
        signature = subprocess.run(
            [openssl, 'dgst', '-sha256', '-sign', str(private_key.resolve(strict=True)),
             '-sigopt', 'rsa_padding_mode:pss', '-sigopt', 'rsa_pss_saltlen:32',
             '-sigopt', 'rsa_mgf1_md:sha256', str(message)],
            stdout=subprocess.PIPE, check=True,
        ).stdout
    raw = encode_license(payload, signature)
    # Self-check against the release public key before writing anything. Use the
    # signed start date here so the issuer can also prepare future licenses.
    claims = verify_license(raw, modulus, machine, fleet, today=date.fromisoformat(not_before))
    with destination.open('xb') as stream:
        stream.write(raw)
    return claims['license_id']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('machine-code', help='Print only this Windows installation’s hashed machine code')
    smoke = actions.add_parser('smoke-key', help='Generate a synthetic non-production fleet test fixture')
    smoke.add_argument('--output', type=Path, required=True)
    sign = actions.add_parser('issue', help='Issue a signed .nxlic using an offline private key')
    sign.add_argument('--private-key', required=True, type=Path)
    sign.add_argument('--public-key', required=True, type=Path)
    sign.add_argument('--machine', required=True)
    sign.add_argument('--fleet', required=True, help='Customer isolated-fleet fingerprint, not the fleet key')
    sign.add_argument('--not-before', default=today_utc().isoformat(), metavar='YYYY-MM-DD')
    sign.add_argument('--expires', metavar='YYYY-MM-DD', help='Last valid UTC date; omit for perpetual')
    sign.add_argument('--output', required=True, type=Path)
    sign.add_argument('--openssl', help='OpenSSL executable path (otherwise found on PATH)')
    args = parser.parse_args()
    try:
        if args.action == 'machine-code':
            print(machine_code())
        elif args.action == 'smoke-key':
            key = secrets.token_bytes(32)
            code = fleet_code(key)
            with args.output.open('xb') as stream:
                stream.write(key)
            print(code)  # Only the fingerprint, never the dummy key.
        else:
            openssl = args.openssl or shutil.which('openssl')
            if openssl is None:
                parser.error('OpenSSL was not found; specify --openssl')
            license_id = issue(args.private_key, args.public_key, args.machine, args.fleet, args.not_before,
                               args.expires, args.output, openssl)
            print(f'Issued {license_id}: {args.output}')
    except subprocess.CalledProcessError:
        parser.exit(1, 'OpenSSL failed to sign the license; nothing was issued.\n')
    except (OSError, ValueError) as exc:
        parser.exit(1, f'License operation failed: {exc}\n')


if __name__ == '__main__':
    main()
