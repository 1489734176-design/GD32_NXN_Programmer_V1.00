"""Execute the Keil-built sealed asset reader against publisher and OpenSSL fixtures.

Set SEALED_TEST_ARMCC to the bin directory of ARM Compiler 5 and
SEALED_TEST_CMSIS to the CMSIS/Core/Include directory of the Keil CMSIS pack.
Install Python unicorn. Node.js supplies the independent OpenSSL test vector.
"""
import hashlib
import hmac
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
import zlib


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "USER" / "APP"
FATFS = ROOT / "USER" / "FATFS"
SDK = ROOT / "GD32F10x_Firmware_Library"
BOOT_BASE = 0x08000000
RECORD_ADDR = 0x0800BF80
READER_BASE = 0x0800C000
FMC_OBSTAT = 0x4002201C
BOOT_PREFIX = b"test bootloader\0NXBL-FLEET-v1\0".ljust(RECORD_ADDR - BOOT_BASE, b"\xff")
KEY = bytes(range(32))
UID = bytes(range(12, 24))
REVISION = bytes(range(32, 48))
HEADER_SIZE = 26
PROGRAM = bytes((n * 11) % 253 for n in range(1057))
SLOT = 87
FR_OK = 0
FR_DISK_ERR = 1
FR_DENIED = 7
FR_INVALID_OBJECT = 9


def independent_fixture(data, key=KEY, revision=REVISION, slot=SLOT, role=1, version=4):
    magic = f"NXS{version}".encode()
    if version == 4:
        header = struct.pack("<4s16sBBI", magic, revision, slot, role, len(data))
        info = b"NX sealed asset v4" + bytes([slot, role])
    else:
        header = struct.pack("<4s12s16sBBI", magic, UID, revision, slot, role, len(data))
        info = f"NX sealed asset v{version}".encode() + UID + bytes([slot, role])
    prk = hmac.digest(revision, key, "sha256")
    enc = hmac.digest(prk, info + b"\1", "sha256")
    mac = hmac.digest(prk, enc + info + b"\2", "sha256")
    ciphertext = subprocess.run(
        ["node", "-e", "const c=require('crypto'), fs=require('fs');"
         "process.stdout.write(c.createCipheriv('chacha20',Buffer.from(process.argv[1],'hex'),"
         "Buffer.alloc(16)).update(fs.readFileSync(0)))", enc.hex()],
        input=data, capture_output=True, check=True,
    ).stdout
    result = bytearray(header)
    for number, offset in enumerate(range(0, len(data), 512)):
        block = ciphertext[offset:offset + 512]
        result += block + hmac.digest(mac, header + struct.pack("<I", number) + block, "sha256")[:16]
    return bytes(result)


def fleet_record(key=KEY, prefix=BOOT_PREFIX):
    body = b"NXFLEET1" + key + hashlib.sha256(prefix).digest()
    return (body + struct.pack("<I", zlib.crc32(body))).ljust(128, b"\xff")


STUBS = r'''
#include <stdint.h>
#include "ff.h"
#include "sealed_asset.h"
#include "secure_device.h"
sealed_file_t test_asset;
uint32_t test_file_size;
uint32_t test_uid[3];
uint32_t test_uid_reads;

FRESULT f_open(FIL *file, const TCHAR *path, BYTE mode) {
    (void)path; (void)mode; file->obj.objsize = test_file_size; return FR_OK;
}
FRESULT f_close(FIL *file) { (void)file; return FR_OK; }
FRESULT f_read(FIL *file, void *buf, UINT size, UINT *read_count) {
    (void)file; (void)buf; (void)size; (void)read_count; return FR_INT_ERR;
}
FRESULT f_lseek(FIL *file, FSIZE_t offset) { (void)file; (void)offset; return FR_INT_ERR; }
void burn_quota_device_id(uint32_t uid[3]) {
    ++test_uid_reads;
    uid[0] = test_uid[0]; uid[1] = test_uid[1]; uid[2] = test_uid[2];
}
'''


def build_reader(compiler, cmsis, folder):
    stub = folder / "stubs.c"
    stub.write_text(STUBS, encoding="ascii")
    sources = [APP / "sealed_asset.c", APP / "secure_device.c", APP / "quota_auth.c", stub]
    includes = [APP, FATFS, ROOT / "DAPlink/inc", SDK / "CMSIS", SDK / "CMSIS/GD/GD32F10x/Include",
                SDK / "GD32F10x_standard_peripheral/Include", cmsis]
    include_flags = [flag for include in includes for flag in ("-I", str(include))]
    for src in sources:
        subprocess.run([str(compiler / "armcc.exe"), "--cpu=Cortex-M3", "-O2", "-c",
                        "-DGD32F10X_HD", *include_flags, str(src),
                        "-o", f"{src.stem}.o"], cwd=folder, check=True)
    subprocess.run([str(compiler / "armlink.exe"), "--entry=sealed_open", "--no_remove",
                    f"--ro_base={READER_BASE:#x}", "--rw_base=0x20000000",
                    "-o", "reader.axf", *(f"{src.stem}.o" for src in sources)], cwd=folder, check=True)
    subprocess.run([str(compiler / "fromelf.exe"), "--bin", "--output=reader.bin",
                    "reader.axf"], cwd=folder, check=True)
    return (folder / "reader.axf").read_bytes(), (folder / "reader.bin").read_bytes()


def elf_symbols(image):
    header = struct.unpack_from("<16sHHIIIIIHHHHHH", image)
    sections = [struct.unpack_from("<IIIIIIIIII", image, header[6] + i * header[11])
                for i in range(header[12])]
    symbols = {}
    for section in sections:
        if section[1] != 2:
            continue
        strings = sections[section[6]]
        names = image[strings[4]:strings[4] + strings[5]]
        for offset in range(section[4], section[4] + section[5], section[9]):
            name, value, _, _, _, index = struct.unpack_from("<IIIBBH", image, offset)
            if name and index:
                symbols[names[name:names.index(0, name)].decode("ascii", errors="replace")] = value
    return symbols


@unittest.skipUnless(os.environ.get("SEALED_TEST_ARMCC") and os.environ.get("SEALED_TEST_CMSIS"),
                     "set SEALED_TEST_ARMCC and SEALED_TEST_CMSIS for ARM execution")
class SealedFirmwareTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from unicorn import Uc, UC_ARCH_ARM, UC_HOOK_CODE, UC_MODE_MCLASS, UC_MODE_THUMB
        from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0,
                                       UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_SP)
        cls.cpu = (Uc, UC_ARCH_ARM, UC_MODE_MCLASS | UC_MODE_THUMB, UC_HOOK_CODE)
        cls.regs = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)
        cls.lr, cls.pc, cls.sp = UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_SP
        with tempfile.TemporaryDirectory() as folder:
            elf, cls.binary = build_reader(Path(os.environ["SEALED_TEST_ARMCC"]),
                                           Path(os.environ["SEALED_TEST_CMSIS"]), Path(folder))
        cls.symbols = elf_symbols(elf)
        cls.vector = independent_fixture(PROGRAM)

    def setUp(self):
        factory, arch, mode, hook = self.cpu
        self.uc = factory(arch, mode)
        self.uc.mem_map(BOOT_BASE, 0x40000)
        self.uc.mem_write(BOOT_BASE, BOOT_PREFIX)
        self.uc.mem_write(RECORD_ADDR, fleet_record())
        self.uc.mem_write(READER_BASE, self.binary)
        self.uc.mem_map(0x20000000, 0x10000)
        self.uc.mem_map(0x10000, 0x1000)
        self.uc.mem_map(FMC_OBSTAT & ~0xFFF, 0x1000)
        self.uc.mem_write(FMC_OBSTAT, struct.pack("<I", 2))
        self.uc.mem_write(self.symbols["test_uid"], UID)
        self.uc.mem_write(0x20006000, b"0:/asset.nxs\0")
        self.uc.mem_write(0x20006020, REVISION)
        self.uc.hook_add(hook, self.port)
        self.set_file(self.vector)
        self.read_error = None

    def set_file(self, blob):
        self.file = blob
        self.offset = 0
        self.uc.mem_write(self.symbols["test_file_size"], struct.pack("<I", len(blob)))

    def port(self, uc, address, _size, _data):
        if address == 0x10000:
            uc.emu_stop()
            return
        if address == self.symbols["f_open"] & ~1:
            self.offset = 0
            return
        if address == self.symbols["f_lseek"] & ~1:
            self.offset = uc.reg_read(self.regs[1])
            result = FR_OK
        elif address == self.symbols["f_read"] & ~1:
            dest, count, countptr = (uc.reg_read(reg) for reg in self.regs[1:])
            result = FR_DISK_ERR if self.offset == self.read_error else FR_OK
            if result == FR_OK:
                chunk = self.file[self.offset:self.offset + count]
                self.offset += len(chunk)
                uc.mem_write(dest, chunk)
                uc.mem_write(countptr, struct.pack("<I", len(chunk)))
        else:
            return
        uc.reg_write(self.regs[0], result)
        uc.reg_write(self.pc, uc.reg_read(self.lr))

    def call_firmware(self, name, *args):
        self.uc.reg_write(self.lr, 0x10001)
        self.uc.reg_write(self.sp, 0x2000FF00)
        for reg, value in zip(self.regs, args):
            self.uc.reg_write(reg, value)
        for index, value in enumerate(args[len(self.regs):]):
            self.uc.mem_write(0x2000FF00 + index * 4, struct.pack("<I", value))
        self.uc.emu_start(self.symbols[name] | 1, 0, count=20_000_000)
        self.assertEqual(self.uc.reg_read(self.pc), 0x10000, name)
        return self.uc.reg_read(self.regs[0])

    def call(self, name, *args):
        return self.call_firmware(name, self.symbols["test_asset"], *args)

    def open(self, slot=SLOT, role=1, expected_revision=True):
        return self.call("sealed_open", 0x20006000, slot, role,
                         0x20006020 if expected_revision else 0)

    def read(self, count, offset=None):
        """调用 AC5 读接口，省略明文偏移时使用原顺序游标。"""
        self.uc.mem_write(0x20006060, b"\xde\xad\xbe\xef")
        self.uc.mem_write(0x20007000, b"\xcc" * count)
        args = (0x20007000, count, 0x20006060)
        if offset is None:
            result = self.call("sealed_read", *args)
        else:
            result = self.call("sealed_read_at", offset, *args)
        actual, = struct.unpack("<I", self.uc.mem_read(0x20006060, 4))
        return result, actual, bytes(self.uc.mem_read(0x20007000, count))

    def test_offset_reads_do_not_advance_sequential_cursor(self):
        """跨块、回跳和越过文件尾均不改变下一次顺序读取的位置。"""
        self.assertEqual(self.open(), FR_OK)
        self.assertEqual(self.read(13), (FR_OK, 13, PROGRAM[:13]))
        for offset in (1024, 509, 0, len(PROGRAM), 0xffffffff):
            chunk = PROGRAM[offset:offset + 550]
            self.assertEqual(self.read(550, offset), (FR_OK, len(chunk), chunk.ljust(550, b"\xcc")))
        self.assertEqual(self.read(23), (FR_OK, 23, PROGRAM[13:36]))

    def test_offset_read_rejects_corrupt_block_and_wipes_partial_output(self):
        """定位读跨入损坏块时应清除已输出部分，并关闭失效的文件。"""
        self.set_file(self.vector[:-1] + bytes([self.vector[-1] ^ 1]))
        self.assertEqual(self.open(), FR_OK)
        self.assertEqual(self.read(24, 1015), (FR_DENIED, 0, b"\0" * 9 + b"\xcc" * 15))
        self.assertEqual(self.read(1), (FR_INVALID_OBJECT, 0, b"\xcc"))

    def test_publisher_matches_openssl_and_firmware_reads_across_blocks(self):
        from publisher_seal import _seal_asset

        sealed = _seal_asset(PROGRAM, KEY, REVISION, SLOT, 1)
        self.assertEqual(sealed, self.vector)
        self.set_file(sealed)
        self.assertEqual(self.open(slot=255), FR_OK)
        self.assertEqual(self.call("sealed_size"), len(PROGRAM))
        self.assertEqual(self.uc.mem_read(self.call("sealed_revision"), 16), REVISION)
        for start, end in [(0, 13), (13, 525), (525, 1024), (1024, len(PROGRAM))]:
            self.assertEqual(self.read(end - start), (FR_OK, end - start, PROGRAM[start:end]))
        self.assertEqual(self.read(1), (FR_OK, 0, b"\xcc"))
        self.assertEqual(self.call("sealed_close"), FR_OK)
        self.assertEqual(self.call("sealed_size"), 0)

    def test_slot_role_revision_size_and_first_tag_are_checked_before_open(self):
        for blob, slot, role in [
            (self.vector, SLOT - 1, 1), (self.vector, SLOT, 2),
            (self.vector[:-1], SLOT, 1), (self.vector + b"\0", SLOT, 1),
            (independent_fixture(PROGRAM, key=b"\0" * 32), SLOT, 1),
            (independent_fixture(PROGRAM, revision=b"\0" * 16), SLOT, 1),
            (self.vector[:HEADER_SIZE] + bytes([self.vector[HEADER_SIZE] ^ 1]) +
             self.vector[HEADER_SIZE + 1:], SLOT, 1),
        ]:
            self.set_file(blob)
            self.assertEqual(self.open(slot=slot, role=role), FR_DENIED)
            self.assertEqual(self.call("sealed_revision"), 0)
        self.uc.mem_write(RECORD_ADDR, fleet_record(key=b"\0" * 32))
        self.set_file(self.vector)
        self.assertEqual(self.open(), FR_DENIED)

    def test_two_programmer_uids_can_read_the_same_ciphertext_without_reading_uid(self):
        for uid in (UID, UID[::-1]):
            with self.subTest(uid=uid):
                self.uc.mem_write(self.symbols["test_uid"], uid)
                self.assertEqual(self.open(), FR_OK)
                self.assertEqual(self.read(len(PROGRAM)), (FR_OK, len(PROGRAM), PROGRAM))
                self.assertEqual(self.call("sealed_close"), FR_OK)
                self.assertEqual(self.uc.mem_read(self.symbols["test_uid_reads"], 4), b"\0" * 4)

    def test_legacy_asset_is_rejected(self):
        for version in (1, 2, 3):
            with self.subTest(version=version):
                self.set_file(independent_fixture(PROGRAM, version=version))
                self.assertEqual(self.open(), FR_DENIED)

    def test_readiness_and_decryption_require_valid_fleet_record_and_read_protection(self):
        self.assertEqual(self.call_firmware("secure_image_ready"), 1)
        self.assertEqual(self.uc.mem_read(self.symbols["test_uid_reads"], 4), b"\0" * 4)
        valid_record = fleet_record()
        for record, option_status in [
            (valid_record, 0),
            (valid_record, 3),
            (b"\xff" * 128, 2),
            (valid_record[:72] + bytes([valid_record[72] ^ 1]) + valid_record[73:], 2),
            (valid_record[:-1] + b"\0", 2),
            (fleet_record(prefix=BOOT_PREFIX[:-1] + b"\0"), 2),
            (fleet_record(key=b"\0" * 32), 2),
            (fleet_record(key=b"\xff" * 32), 2),
        ]:
            self.uc.mem_write(FMC_OBSTAT, struct.pack("<I", option_status))
            self.uc.mem_write(RECORD_ADDR, record)
            self.assertEqual(self.call_firmware("secure_image_ready"), 0)
            self.assertEqual(self.open(), FR_DENIED)

    def test_later_corruption_invalidates_reader_and_wipes_partial_output(self):
        corrupted = bytearray(self.vector)
        corrupted[HEADER_SIZE + 528 + 69] ^= 1
        self.set_file(bytes(corrupted))
        self.assertEqual(self.open(), FR_OK)
        self.assertEqual(self.read(530), (FR_DENIED, 0, b"\0" * 512 + b"\xcc" * 18))
        self.assertEqual(self.read(4), (FR_INVALID_OBJECT, 0, b"\xcc" * 4))

    def test_opt_required_role_is_distinct_and_can_be_decrypted(self):
        from publisher_seal import _seal_asset

        role = 0x81
        fixture = independent_fixture(PROGRAM, role=role)
        self.assertEqual(_seal_asset(PROGRAM, KEY, REVISION, SLOT, role), fixture)
        self.set_file(fixture)
        self.assertEqual(self.open(role=1), FR_DENIED)
        self.assertEqual(self.open(role=role), FR_OK)
        self.assertEqual(self.read(len(PROGRAM)), (FR_OK, len(PROGRAM), PROGRAM))

    def test_role_length_limits_include_the_last_allowed_byte(self):
        for role, limit in ((2, 2048), (3, 128)):
            with self.subTest(role=role):
                data = b"\x73" * limit
                self.set_file(independent_fixture(data, role=role))
                self.assertEqual(self.open(role=role), FR_OK)
                self.assertEqual(self.read(limit), (FR_OK, limit, data))
                self.assertEqual(self.call("sealed_close"), FR_OK)
                self.set_file(independent_fixture(data + b"\x73", role=role))
                self.assertEqual(self.open(role=role), FR_DENIED)

    def test_disk_failure_or_short_read_never_releases_data(self):
        for inject_error in (True, False):
            self.set_file(self.vector)
            self.assertEqual(self.open(expected_revision=False), FR_OK)
            if inject_error:
                self.read_error = HEADER_SIZE + 528
            else:
                self.file = self.file[:-10]
            count = 530 if inject_error else len(PROGRAM)
            expected_wiped = 512 if inject_error else 1024
            self.assertEqual(self.read(count),
                             (FR_DISK_ERR, 0, b"\0" * expected_wiped + b"\xcc" * (count - expected_wiped)))
            self.read_error = None


if __name__ == "__main__":
    unittest.main()
