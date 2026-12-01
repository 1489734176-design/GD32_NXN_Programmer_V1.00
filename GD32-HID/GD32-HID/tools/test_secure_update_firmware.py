"""Run the Arm bootloader updater with simulated FatFs and flash peripherals.

Set SEALED_TEST_ARMCC and SEALED_TEST_CMSIS as in test_sealed_firmware.py.
"""
import hmac
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
import zlib

from test_sealed_firmware import elf_symbols


GD32 = Path(__file__).resolve().parents[1]
BOOT = GD32.parents[1] / "Bootloader" / "Bootloader"
SDK = BOOT / "GD32F10x_Firmware_Library"
FLASH = 0x08000000
KEY_ADDRESS = 0x0800BF40
APP = 0x0800C000
STATE = 0x0803D800
PAGE = 2048
KEY = bytes(range(32))
IMAGE = struct.pack("<II", 0x2000C000, APP + 9) + b"\x23" * (PAGE + 3)
FR_OK, FR_DISK_ERR, FR_NO_FILE = 0, 1, 4
OK, MISSING, INVALID, IO_ERROR, FLASH_ERROR = range(5)


def record(key=KEY):
    body = b"NXUPKEY1" + key
    return (body + struct.pack("<I", zlib.crc32(body))).ljust(64, b"\xff")


def package(image=IMAGE, key=KEY, nonce=bytes(range(16))):
    header = struct.pack("<8sI16s", b"NXUPD1\0\0", len(image), nonce)
    data = bytearray(header)
    for index, offset in enumerate(range(0, len(image), PAGE)):
        chunk = image[offset:offset + PAGE]
        message = b"NX-USB-APP-v1" + header + struct.pack("<I", index) + chunk
        data += chunk + hmac.digest(key, message, "sha256")[:16]
    return bytes(data)


C_PERIPHERALS = r'''
#include "ff.h"
#include "gd32f10x_fmc.h"
uint32_t test_size;
uint32_t test_open_result;
FRESULT f_open(FIL *file, const TCHAR *path, BYTE mode) {
    (void)path; (void)mode; file->obj.objsize = test_size; return (FRESULT)test_open_result;
}
FRESULT f_close(FIL *file) { (void)file; return FR_OK; }
FRESULT f_read(FIL *file, void *buf, UINT size, UINT *actual) {
    (void)file; (void)buf; (void)size; (void)actual; return FR_INT_ERR;
}
FRESULT f_lseek(FIL *file, FSIZE_t offset) { (void)file; (void)offset; return FR_INT_ERR; }
void fmc_unlock(void) {}
void fmc_lock(void) {}
void fmc_flag_clear(uint32_t flag) { (void)flag; }
fmc_state_enum fmc_page_erase(uint32_t address) { (void)address; return FMC_WPERR; }
fmc_state_enum fmc_word_program(uint32_t address, uint32_t data) {
    (void)address; (void)data; return FMC_WPERR;
}
'''


def build_updater(work):
    compiler = Path(os.environ["SEALED_TEST_ARMCC"])
    cmsis = Path(os.environ["SEALED_TEST_CMSIS"])
    port = work / "peripherals.c"
    port.write_text(C_PERIPHERALS, encoding="ascii")
    app = GD32 / "USER" / "APP"
    sources = [BOOT / "USER/APP/secure_update.c", app / "quota_auth.c", port]
    paths = [app, BOOT / "USER/APP", BOOT / "USER/FATFS", BOOT / "DAPlink/inc", SDK / "CMSIS",
             SDK / "CMSIS/GD/GD32F10x/Include", SDK / "GD32F10x_standard_peripheral/Include",
             cmsis]
    include = [flag for path in paths for flag in ("-I", str(path))]
    for source in sources:
        subprocess.run([str(compiler / "armcc.exe"), "--cpu=Cortex-M3", "--c99", "-O1", "-c",
                        "-DGD32F10X_HD", "-DQUOTA_AUTH_HMAC_ONLY", *include, str(source),
                        "-o", f"{source.stem}.o"], cwd=work, check=True)
    subprocess.run([str(compiler / "armlink.exe"), "--entry=secure_update_apply", "--no_remove",
                    f"--ro_base={FLASH:#x}", "--rw_base=0x20000000", "-o", "updater.axf",
                    *(f"{source.stem}.o" for source in sources)], cwd=work, check=True)
    subprocess.run([str(compiler / "fromelf.exe"), "--bin", "--output=updater.bin", "updater.axf"],
                   cwd=work, check=True)
    return elf_symbols((work / "updater.axf").read_bytes()), (work / "updater.bin").read_bytes()


@unittest.skipUnless(os.environ.get("SEALED_TEST_ARMCC") and os.environ.get("SEALED_TEST_CMSIS"),
                     "set SEALED_TEST_ARMCC and SEALED_TEST_CMSIS for ARM execution")
class SecureUpdateFirmwareTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            cls.symbols, cls.binary = build_updater(Path(folder))

    def setUp(self):
        from unicorn import Uc, UC_ARCH_ARM, UC_HOOK_CODE, UC_MODE_MCLASS, UC_MODE_THUMB
        from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0,
                                       UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_SP)
        self.regs = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)
        self.lr, self.pc, self.sp = UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_SP
        self.uc = Uc(UC_ARCH_ARM, UC_MODE_MCLASS | UC_MODE_THUMB)
        self.uc.mem_map(FLASH, 0x40000)
        self.uc.mem_write(FLASH, b"\xff" * 0x40000)
        self.uc.mem_write(FLASH, self.binary)
        self.uc.mem_write(KEY_ADDRESS, record())
        self.uc.mem_map(0x20000000, 0xC000)
        self.uc.mem_map(0x10000, 0x1000)
        self.return_address = 0x10000
        self.hooks = {self.symbols[name] & ~1: name for name in (
            "f_open", "f_read", "f_lseek", "fmc_page_erase", "fmc_word_program")}
        self.uc.hook_add(UC_HOOK_CODE, self.peripheral)
        self.fail_erase = None
        self.bad_program = None
        self.mutations = []
        self.stage(package())

    def stage(self, blob, replacement=None, open_result=FR_OK, read_failure=None):
        self.blob, self.replacement = blob, replacement
        self.read_failure = read_failure
        self.uc.mem_write(self.symbols["test_size"], struct.pack("<I", len(blob)))
        self.uc.mem_write(self.symbols["test_open_result"], struct.pack("<I", open_result))

    def peripheral(self, uc, address, _size, _data):
        if address == self.return_address:
            uc.emu_stop()
            return
        name = self.hooks.get(address)
        if not name:
            return
        r0, r1, r2, r3 = (uc.reg_read(reg) for reg in self.regs)
        result = 0
        if name == "f_open":
            self.assertEqual(bytes(uc.mem_read(r1, 22)).split(b"\0", 1)[0], b"0:/update/DAPlink.upd")
            self.offset = 0
            self.blob_now = self.blob
            return
        if name == "f_lseek":
            self.offset = r1
            if self.replacement is not None:
                self.blob_now = self.replacement
        elif name == "f_read":
            if self.offset == self.read_failure:
                result = FR_DISK_ERR
            else:
                chunk = self.blob_now[self.offset:self.offset + r2]
                if chunk:
                    uc.mem_write(r1, chunk)
                uc.mem_write(r3, struct.pack("<I", len(chunk)))
                self.offset += len(chunk)
        elif name == "fmc_page_erase":
            self.mutations.append((name, r0))
            self.assertIn(r0, range(APP, APP + 0x30000, PAGE) if r0 != STATE else (STATE,))
            result = int(r0 == self.fail_erase)
            if not result:
                uc.mem_write(r0, b"\xff" * PAGE)
        elif name == "fmc_word_program":
            self.mutations.append((name, r0))
            self.assertTrue(r0 == STATE or APP <= r0 < APP + 0x30000)
            old, = struct.unpack("<I", uc.mem_read(r0, 4))
            self.assertEqual(old & r1, r1)
            if r0 != self.bad_program:
                uc.mem_write(r0, struct.pack("<I", r1))
        uc.reg_write(self.regs[0], result)
        uc.reg_write(self.pc, uc.reg_read(self.lr))

    def call(self, name="secure_update_apply"):
        self.uc.reg_write(self.lr, self.return_address | 1)
        self.uc.reg_write(self.sp, 0x2000BFF8)
        self.uc.emu_start(self.symbols[name] | 1, 0, count=20_000_000)
        self.assertEqual(self.uc.reg_read(self.pc), self.return_address, name)
        return self.uc.reg_read(self.regs[0])

    def test_missing_file_and_invalid_keys_or_packages_do_not_touch_flash(self):
        self.stage(b"", open_result=FR_NO_FILE)
        self.assertEqual(self.call(), MISSING)
        for key_record in (b"\xff" * 64, record(b"\x11" * 32), record()[:-1] + b"\0",
                           record()[:40] + b"\xff" * 24):
            self.uc.mem_write(KEY_ADDRESS, key_record)
            self.assertEqual(self.call("secure_update_available"), 0)
            self.assertEqual(self.call(), INVALID)
        self.uc.mem_write(KEY_ADDRESS, record())
        self.assertEqual(self.call("secure_update_available"), 1)
        normal = package()
        for blob in (normal[:-1], normal + b"\0", package(key=KEY[::-1]),
                     normal[:-1] + bytes([normal[-1] ^ 1]), package(b"\0" * 7),
                     package(b"\0" * (0x30000 + 1)), package(b"\0" * PAGE),
                     package(IMAGE[:4] + struct.pack("<I", APP + len(IMAGE) + 2) + IMAGE[8:])):
            with self.subTest(length=len(blob), ending=blob[-4:]):
                self.stage(blob)
                self.assertEqual(self.call(), INVALID)
        self.stage(normal, read_failure=28 + PAGE + 16)
        self.assertEqual(self.call(), IO_ERROR)
        self.assertEqual(self.mutations, [])

    def test_apply_recovers_after_flash_error_and_identical_package_never_rewrites(self):
        self.fail_erase = APP + PAGE
        self.assertEqual(self.call(), FLASH_ERROR)
        self.assertEqual(self.mutations[0], ("fmc_word_program", STATE))
        self.assertEqual(self.call("secure_update_pending"), 1)
        self.fail_erase = None
        self.mutations.clear()
        self.assertEqual(self.call(), OK)
        self.assertEqual(bytes(self.uc.mem_read(APP, 2 * PAGE)), IMAGE.ljust(2 * PAGE, b"\xff"))
        self.assertEqual(self.mutations[-1], ("fmc_page_erase", STATE))
        self.assertEqual(self.call("secure_update_pending"), 0)
        self.mutations.clear()
        self.assertEqual(self.call(), OK)
        self.assertEqual(self.mutations, [])

    def test_second_pass_validates_each_block_with_the_original_header(self):
        good = package()
        independent = package(nonce=b"\x33" * 16)
        boundary = 28 + PAGE + 16
        self.stage(good, replacement=good[:boundary] + independent[boundary:])
        self.assertEqual(self.call(), INVALID)
        self.assertEqual(self.call("secure_update_pending"), 1)
        self.assertEqual(bytes(self.uc.mem_read(APP, PAGE)), IMAGE[:PAGE])
        self.assertEqual(bytes(self.uc.mem_read(APP + PAGE, PAGE)), b"\xff" * PAGE)

    def test_page_readback_and_erased_padding_affect_completion(self):
        self.bad_program = APP
        self.assertEqual(self.call(), FLASH_ERROR)
        self.assertEqual(self.call("secure_update_pending"), 1)
        self.bad_program = None
        self.uc.mem_write(APP, IMAGE)
        self.uc.mem_write(APP + len(IMAGE), b"\0")
        self.mutations.clear()
        self.assertEqual(self.call(), OK)
        self.assertEqual([a for op, a in self.mutations if op == "fmc_page_erase"], [APP + PAGE, STATE])
        self.assertEqual(self.call("secure_update_pending"), 0)
