"""Offline desktop entitlements. Independent of NX device sealing and service auth."""
import base64
import binascii
import ctypes
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import struct
from uuid import UUID

PRODUCT = 'nx-writer-commercial'
FILE_PREFIX = b'NXLIC1'
SIGN_DOMAIN = b'NX-Writer Commercial offline license v1\0'
MACHINE_DOMAIN = b'NX-Writer Commercial Windows machine v1\0'
FLEET_DOMAIN = b'NX-Writer Commercial isolated fleet v1\0'
LICENSE_PATH = Path('NXN/NX-Writer-Commercial/license.nxlic')
MAX_LICENSE_BYTES = 4096
RSA_BYTES = 384  # RSA-3072, public exponent 65537, PSS/SHA-256 with 32-byte salt.
# Canonical SPKI from OpenSSL's `pkey -pubout`: rsaEncryption + NULL,
# a BIT STRING with no unused bits, and a positive 3072-bit RSA modulus.
SPKI_PREFIX = bytes.fromhex('308201a2300d06092a864886f70d01010105000382018f003082018a0282018100')
SPKI_SUFFIX = bytes.fromhex('0203010001')
CLAIM_FIELDS = {'version', 'product', 'license_id', 'machine', 'fleet', 'not_before', 'expires'}


class LicenseError(ValueError):
    """Fixed reason codes suitable for local activation UI (no user data)."""


def today_utc():
    return datetime.now(timezone.utc).date()


def machine_code_for(guid):
    identity = UUID(guid)
    if identity.int == 0:
        raise ValueError('Empty Windows machine identity')
    return hashlib.sha256(MACHINE_DOMAIN + identity.bytes).hexdigest().upper()


def machine_code():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Cryptography',
                            0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            guid, kind = winreg.QueryValueEx(key, 'MachineGuid')
        if kind != winreg.REG_SZ or not isinstance(guid, str):
            raise ValueError
        return machine_code_for(guid)
    except (ImportError, OSError, ValueError):
        raise LicenseError('windows') from None


def fleet_code(key):
    if not isinstance(key, bytes) or len(key) != 32 or len(set(key)) < 2:
        raise LicenseError('fleet_file')
    return hashlib.sha256(FLEET_DOMAIN + key).hexdigest().upper()


def license_file(local=None):
    folder = Path(os.environ.get('LOCALAPPDATA', '') if local is None else local)
    if not folder.is_absolute():
        raise LicenseError('location')
    return folder / LICENSE_PATH


def read_license(path):
    try:
        with path.open('rb') as stream:
            data = stream.read(MAX_LICENSE_BYTES + 1)
    except FileNotFoundError:
        raise LicenseError('missing') from None
    except OSError:
        raise LicenseError('file') from None
    if not data or len(data) > MAX_LICENSE_BYTES:
        raise LicenseError('format')
    return data


def _is_modulus(value):
    return (isinstance(value, bytes) and len(value) == RSA_BYTES
            and value[0] >= 128 and value[-1] & 1 != 0)


def read_public_key(path):
    with path.open('rb') as stream:
        pem = stream.read(2049)
    lines = pem.splitlines()
    problem = 'Expected an RSA-3072 public SPKI PEM (exponent 65537), not a private key'
    if (len(pem) > 2048 or len(lines) < 3 or lines[0] != b'-----BEGIN PUBLIC KEY-----'
            or lines[-1] != b'-----END PUBLIC KEY-----'):
        raise ValueError(problem)
    try:
        der = base64.b64decode(b''.join(lines[1:-1]), validate=True)
    except binascii.Error:
        raise ValueError(problem) from None
    modulus = der[len(SPKI_PREFIX):-len(SPKI_SUFFIX)]
    if not _is_modulus(modulus) or der != SPKI_PREFIX + modulus + SPKI_SUFFIX:
        raise ValueError(problem)
    return modulus


def public_fingerprint(modulus):
    return hashlib.sha256(SPKI_PREFIX + modulus + SPKI_SUFFIX).hexdigest()


def _canonical(claims):
    return json.dumps(claims, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode('ascii')


def _date(text):
    if not isinstance(text, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', text):
        raise ValueError('Expected YYYY-MM-DD')
    return date.fromisoformat(text)


def _claims(payload):
    claims = json.loads(payload.decode('ascii'))
    if (not isinstance(claims, dict) or claims.keys() != CLAIM_FIELDS
            or type(claims['version']) is not int or claims['version'] != 1
            or claims['product'] != PRODUCT or _canonical(claims) != payload
            or not isinstance(claims['license_id'], str)
            or not re.fullmatch(r'[0-9a-f]{32}', claims['license_id'])
            or any(not isinstance(claims[field], str) or not re.fullmatch(r'[0-9A-F]{64}', claims[field])
                   for field in ('machine', 'fleet'))):
        raise ValueError('Invalid license claims')
    start = _date(claims['not_before'])
    end = None if claims['expires'] is None else _date(claims['expires'])
    if end is not None and end < start:
        raise ValueError('License expiry precedes its start date')
    return claims, start, end


def make_payload(machine, fleet, license_id, not_before, expires):
    payload = _canonical(dict(version=1, product=PRODUCT, license_id=license_id, machine=machine,
                              fleet=fleet, not_before=not_before, expires=expires))
    _claims(payload)
    return payload


def encode_license(payload, signature):
    return b'.'.join((FILE_PREFIX, base64.b64encode(payload), base64.b64encode(signature))) + b'\n'


def _decode_license(raw):
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_LICENSE_BYTES:
        raise LicenseError('format')
    # A final CRLF or LF is allowed; the two encoded fields are otherwise exact.
    parts = raw.removesuffix(b'\n').removesuffix(b'\r').split(b'.')
    if len(parts) != 3 or parts[0] != FILE_PREFIX:
        raise LicenseError('format')
    try:
        payload, sig = (base64.b64decode(field, validate=True) for field in parts[1:])
    except binascii.Error:
        raise LicenseError('format') from None
    if (not payload or len(sig) != RSA_BYTES or base64.b64encode(payload) != parts[1]
            or base64.b64encode(sig) != parts[2]):
        raise LicenseError('format')
    return payload, sig


class _PSSPadding(ctypes.Structure):
    _fields_ = [('pszAlgId', ctypes.c_wchar_p), ('cbSalt', ctypes.c_ulong)]


def _cng_verify(modulus, digest, signature):
    # Use the Windows CNG implementation, never a DLL in the working directory.
    try:
        bcrypt = ctypes.WinDLL('bcrypt.dll', winmode=0x00000800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    except (AttributeError, OSError):
        raise LicenseError('verifier') from None
    handle, pointer = ctypes.c_void_p, ctypes.c_char_p
    uint, wide = ctypes.c_ulong, ctypes.c_wchar_p
    for name, types in (
        ('BCryptOpenAlgorithmProvider', (ctypes.POINTER(handle), wide, wide, uint)),
        ('BCryptImportKeyPair', (handle, handle, wide, ctypes.POINTER(handle), pointer, uint, uint)),
        ('BCryptVerifySignature', (handle, ctypes.POINTER(_PSSPadding), pointer, uint, pointer, uint, uint)),
        ('BCryptDestroyKey', (handle,)),
        ('BCryptCloseAlgorithmProvider', (handle, uint)),
    ):
        native = getattr(bcrypt, name)
        native.argtypes, native.restype = types, ctypes.c_int32
    exponent = b'\x01\x00\x01'
    blob = struct.pack('<6I', 0x31415352, RSA_BYTES * 8, len(exponent), RSA_BYTES, 0, 0) + exponent + modulus
    provider, public_key = handle(), handle()
    if bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(provider), 'RSA', None, 0) != 0:
        raise LicenseError('verifier')
    try:
        if bcrypt.BCryptImportKeyPair(provider, None, 'RSAPUBLICBLOB', ctypes.byref(public_key),
                                      blob, len(blob), 0) != 0:
            raise LicenseError('trust')
        try:
            padding = _PSSPadding('SHA256', 32)
            status = bcrypt.BCryptVerifySignature(public_key, ctypes.byref(padding), digest, len(digest),
                                                  signature, len(signature), 0x00000008)  # BCRYPT_PAD_PSS
            if (status & 0xffffffff) == 0xc000a000:  # STATUS_INVALID_SIGNATURE
                raise LicenseError('signature')
            if status != 0:
                raise LicenseError('verifier')
        finally:
            bcrypt.BCryptDestroyKey(public_key)
    finally:
        bcrypt.BCryptCloseAlgorithmProvider(provider, 0)


def verify_license(raw, modulus, machine, fleet, *, today=None):
    if not _is_modulus(modulus):
        raise LicenseError('trust')
    payload, signature = _decode_license(raw)
    _cng_verify(modulus, hashlib.sha256(SIGN_DOMAIN + payload).digest(), signature)
    try:
        claims, start, end = _claims(payload)
    except (ValueError, RecursionError):
        raise LicenseError('format') from None
    if claims['machine'] != machine:
        raise LicenseError('machine')
    if claims['fleet'] != fleet:
        raise LicenseError('fleet')
    day = today_utc() if today is None else today
    if day < start:
        raise LicenseError('not_yet')
    if end is not None and day > end:
        raise LicenseError('expired')
    return claims
