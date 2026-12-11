"""Customer-local fleet provisioning and current-user Windows DPAPI storage."""
import ctypes
import os
from pathlib import Path
import tempfile

from license_core import LicenseError, fleet_code, license_file
from publisher_secret import BOOT_MARKER, FLEET_RECORD_OFFSET, pair_bootloader, read_paired_bootloader
from release_policy import check_factory_bootloader

FLEET_FILENAME = 'isolated-fleet.dpapi'


class _Blob(ctypes.Structure):
    _fields_ = [('size', ctypes.c_ulong), ('data', ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(data, *, protect):
    try:
        crypt = ctypes.WinDLL('crypt32.dll', winmode=0x00000800)
        kernel = ctypes.WinDLL('kernel32.dll', winmode=0x00000800)
    except (AttributeError, OSError):
        raise LicenseError('fleet_file') from None
    source = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    blob, result = _Blob(len(data), source), _Blob()
    operation = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    blobptr = ctypes.POINTER(_Blob)
    operation.argtypes = (blobptr, ctypes.c_wchar_p if protect else ctypes.c_void_p,
                          blobptr, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, blobptr)
    operation.restype = ctypes.c_int
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = (ctypes.c_void_p,), ctypes.c_void_p
    try:
        # No UI and no CRYPTPROTECT_LOCAL_MACHINE: only this Windows user can unprotect.
        if not operation(ctypes.byref(blob), None, None, None, None, 1, ctypes.byref(result)):
            raise LicenseError('fleet_file')
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(source, 0, len(data))
        if result.data:
            ctypes.memset(result.data, 0, result.size)
            kernel.LocalFree(result.data)


def fleet_file(local=None):
    return license_file(local).with_name(FLEET_FILENAME)


def atomic_write(destination, raw):
    temp = None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.nx-', delete=False) as work:
            temp = Path(work.name)
            work.write(raw)
        os.replace(temp, destination)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def store_fleet(path, key):
    fleet_code(key)  # Check the decrypted key format before protecting it.
    atomic_write(path, _dpapi(key, protect=True))


def load_fleet(path):
    try:
        with path.open('rb') as stream:
            data = stream.read(4097)
    except FileNotFoundError:
        raise LicenseError('fleet_missing') from None
    except OSError:
        raise LicenseError('fleet_file') from None
    if not data or len(data) > 4096:
        raise LicenseError('fleet_file')
    key = _dpapi(data, protect=False)
    fleet_code(key)
    return key


def create_pair(template, destination):
    """Generate a fresh fleet key on the customer's PC; never re-use a factory key."""
    with template.open('rb') as stream:
        code = stream.read(FLEET_RECORD_OFFSET + 1)
    check_factory_bootloader(code)
    if BOOT_MARKER not in code:
        code += BOOT_MARKER
    bootloader, key = pair_bootloader(code)
    with destination.open('xb') as stream:
        stream.write(bootloader)
    return key


def restore_pair(path):
    bootloader, key = read_paired_bootloader(path)
    check_factory_bootloader(bootloader[:FLEET_RECORD_OFFSET])
    return key
