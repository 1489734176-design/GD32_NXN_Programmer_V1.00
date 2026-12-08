"""Run the Bootloader sealed firmware updater on Arm with simulated FatFs and flash.

Set SEALED_TEST_ARMCC and SEALED_TEST_CMSIS as in test_sealed_firmware.py.
"""
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
import uuid

from test_sealed_firmware import elf_symbols, fleet_record


GD32 = Path(__file__).resolve().parents[1]
BOOT = GD32.parents[1] / "Bootloader" / "Bootloader"
SDK = BOOT / "GD32F10x_Firmware_Library"
FLASH = 0x08000000
RECORD_ADDR = 0x0800BF80
APP = 0x0800C000
STATE = 0x0803D800
FMC_OBSTAT = 0x4002201C
PAGE = 2048
KEY = bytes(range(32))
APP_IMAGE = struct.pack("<II", 0x2000C000, APP + 0x101) + bytes((n * 7 + 3) % 251 for n in range(5000))
FR_OK, FR_DISK_ERR, FR_NO_FILE = 0, 1, 4
OK, MISSING, NO_KEY, INVALID, IO_ERROR, FLASH_ERROR, RDP_OFF, BAD_OPTIONS, BAD_RECORD = range(9)
HEADER = 26


def seal(app=APP_IMAGE, key=KEY, revision=None):
    from publisher_seal import seal_firmware

    return seal_firmware(app, "DAPlink.bin", key, revision or uuid.UUID(int=0x1234))


def raw_seal(app, slot=0xFE, role=4, key=KEY):
    from publisher_seal import _seal_asset

    return _seal_asset(app, key, bytes(range(16)), slot, role)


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
FRESULT f_unlink(const TCHAR *path) { (void)path; return FR_OK; }
FRESULT f_write(FIL *file, const void *buf, UINT size, UINT *written) {
    (void)file; (void)buf; *written = size; return FR_OK;
}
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
    sources = [BOOT / "USER/APP/sealed_update.c", app / "quota_auth.c", port]
    paths = [app, BOOT / "USER/APP", BOOT / "USER/FATFS", BOOT / "DAPlink/inc", SDK / "CMSIS",
             SDK / "CMSIS/GD/GD32F10x/Include", SDK / "GD32F10x_standard_peripheral/Include",
             cmsis]
    include = [flag for path in paths for flag in ("-I", str(path))]
    for source in sources:
        subprocess.run([str(compiler / "armcc.exe"), "--cpu=Cortex-M3", "--c99", "-O1", "-c",
                        "-DGD32F10X_HD", "-DQUOTA_AUTH_HMAC_ONLY", *include, str(source),
                        "-o", f"{source.stem}.o"], cwd=work, check=True)
    subprocess.run([str(compiler / "armlink.exe"), "--entry=sealed_update_apply", "--no_remove",
                    f"--ro_base={FLASH:#x}", "--rw_base=0x20000000", "-o", "updater.axf",
                    *(f"{source.stem}.o" for source in sources)], cwd=work, check=True)
    subprocess.run([str(compiler / "fromelf.exe"), "--bin", "--output=updater.bin", "updater.axf"],
                   cwd=work, check=True)
    return elf_symbols((work / "updater.axf").read_bytes()), (work / "updater.bin").read_bytes()


@unittest.skipUnless(os.environ.get("SEALED_TEST_ARMCC") and os.environ.get("SEALED_TEST_CMSIS"),
                     "set SEALED_TEST_ARMCC and SEALED_TEST_CMSIS for ARM execution")
class SealedUpdateFirmwareTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            cls.symbols, cls.binary = build_updater(Path(folder))
        assert len(cls.binary) < RECORD_ADDR - FLASH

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
        self.uc.mem_write(RECORD_ADDR, fleet_record())
        self.uc.mem_map(0x20000000, 0xC000)
        self.uc.mem_map(0x10000, 0x1000)
        self.uc.mem_map(FMC_OBSTAT & ~0xFFF, 0x1000)
        self.uc.mem_write(FMC_OBSTAT, struct.pack("<I", 2))
        self.return_address = 0x10000
        self.hooks = {self.symbols[name] & ~1: name for name in (
            "f_open", "f_read", "f_lseek", "fmc_page_erase", "fmc_word_program")}
        self.uc.hook_add(UC_HOOK_CODE, self.peripheral)
        self.fail_erase = None
        self.mutations = []
        self.progress = []
        package, self.summary = seal()
        self.stage(package)

    def stage(self, blob, replacement=None, open_result=FR_OK, read_failure=None):
        self.blob, self.replacement = blob, replacement
        self.read_failure = read_failure
        self.uc.mem_write(self.symbols["test_size"], struct.pack("<I", len(blob)))
        self.uc.mem_write(self.symbols["test_open_result"], struct.pack("<I", open_result))

    def peripheral(self, uc, address, _size, _data):
        if address == self.return_address:
            uc.emu_stop()
            return
        if address == self.progress_address:
            self.progress.append(tuple(uc.reg_read(reg) for reg in self.regs[:3]))
            uc.reg_write(self.pc, uc.reg_read(self.lr))
            return
        name = self.hooks.get(address)
        if not name:
            return
        r0, r1, r2, r3 = (uc.reg_read(reg) for reg in self.regs)
        result = 0
        if name == "f_open":
            self.assertEqual(bytes(uc.mem_read(r1, 22)).split(b"\0", 1)[0], b"0:/update/DAPlink.nxu")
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
            uc.mem_write(r0, struct.pack("<I", r1))
        uc.reg_write(self.regs[0], result)
        uc.reg_write(self.pc, uc.reg_read(self.lr))

    progress_address = 0x10100

    def call(self, name="sealed_update_apply", progress=False):
        self.uc.mem_write(0x20008000, b"\xee" * 4)
        self.uc.reg_write(self.regs[0], 0x20008000)
        self.uc.reg_write(self.regs[1], (self.progress_address | 1) if progress else 0)
        self.uc.reg_write(self.lr, self.return_address | 1)
        self.uc.reg_write(self.sp, 0x2000BFF8)
        self.uc.emu_start(self.symbols[name] | 1, 0, count=80_000_000)
        self.assertEqual(self.uc.reg_read(self.pc), self.return_address, name)
        return self.uc.reg_read(self.regs[0])

    def checksum(self):
        return struct.unpack("<I", self.uc.mem_read(0x20008000, 4))[0]

    def pending(self):
        return self.call("sealed_update_pending")

    def test_publisher_package_installs_with_its_burn_code(self):
        self.assertEqual(self.call(progress=True), OK)
        self.assertEqual(self.checksum(), self.summary["checksum"])
        self.assertEqual(self.checksum(), sum(APP_IMAGE) & 0xFFFFFFFF)
        pages = (len(APP_IMAGE) + PAGE - 1) // PAGE
        self.assertEqual(bytes(self.uc.mem_read(APP, pages * PAGE)), APP_IMAGE.ljust(pages * PAGE, b"\xff"))
        self.assertEqual(self.mutations[0], ("fmc_word_program", STATE))
        self.assertEqual(self.mutations[-1], ("fmc_page_erase", STATE))
        self.assertEqual(self.pending(), 0)
        self.assertEqual(self.progress[-1], (1, len(APP_IMAGE), len(APP_IMAGE)))
        self.assertIn((0, len(APP_IMAGE), len(APP_IMAGE)), self.progress)
        self.mutations.clear()
        self.assertEqual(self.call(), OK)
        self.assertEqual(self.mutations, [])

    def test_rejections_never_touch_flash(self):
        self.stage(b"", open_result=FR_NO_FILE)
        self.assertEqual(self.call(), MISSING)
        package, _ = seal()
        image_asset = raw_seal(APP_IMAGE, slot=3, role=1)
        bad_vector = raw_seal(APP_IMAGE[:4] + struct.pack("<I", APP + len(APP_IMAGE) + 1) + APP_IMAGE[8:])
        for blob in (package[:-1], package + b"\0", package[:-1] + bytes([package[-1] ^ 1]),
                     package[:HEADER + 9] + bytes([package[HEADER + 9] ^ 0x40]) + package[HEADER + 10:],
                     seal(key=KEY[::-1])[0], image_asset, raw_seal(APP_IMAGE, role=1), bad_vector,
                     raw_seal(b"\0" * 7), b"NXS3" + package[4:]):
            with self.subTest(length=len(blob), ending=blob[-4:].hex()):
                self.stage(blob)
                self.assertEqual(self.call(), INVALID)
        self.stage(package, read_failure=HEADER + 512 + 16)
        self.assertEqual(self.call(), IO_ERROR)
        self.assertEqual(self.mutations, [])
        self.assertEqual(self.pending(), 0)

    def test_key_requires_read_protection_and_a_valid_record(self):
        self.uc.mem_write(FMC_OBSTAT, struct.pack("<I", 0))
        self.assertEqual(self.call(), RDP_OFF)
        self.uc.mem_write(FMC_OBSTAT, struct.pack("<I", 3))
        self.assertEqual(self.call(), BAD_OPTIONS)
        self.uc.mem_write(FMC_OBSTAT, struct.pack("<I", 2))
        for record in (b"\xff" * 128, fleet_record()[:-1] + b"\0", fleet_record(b"\x11" * 32)[:40] + b"\0" * 88):
            self.uc.mem_write(RECORD_ADDR, record)
            self.assertEqual(self.call(), BAD_RECORD)
        self.assertEqual(self.mutations, [])

    def test_flash_error_leaves_pending_then_retry_completes(self):
        self.fail_erase = APP + PAGE
        self.assertEqual(self.call(), FLASH_ERROR)
        self.assertEqual(self.pending(), 1)
        self.fail_erase = None
        self.assertEqual(self.call(), OK)
        self.assertEqual(self.pending(), 0)
        self.assertEqual(bytes(self.uc.mem_read(APP, len(APP_IMAGE))), APP_IMAGE)

    def test_second_pass_accepts_only_blocks_of_the_authenticated_header(self):
        package, _ = seal()
        other, _ = seal(revision=uuid.UUID(int=0x5678))
        boundary = HEADER + 4 * (512 + 16)
        self.stage(package, replacement=package[:boundary] + other[boundary:])
        self.assertEqual(self.call(), INVALID)
        self.assertEqual(self.pending(), 1)
        self.assertEqual(bytes(self.uc.mem_read(APP, PAGE)), APP_IMAGE[:PAGE])
        self.assertEqual(bytes(self.uc.mem_read(APP + PAGE, PAGE)), b"\xff" * PAGE)


if __name__ == "__main__":
    unittest.main()
