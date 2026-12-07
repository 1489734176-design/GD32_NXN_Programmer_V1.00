"""Customer-side programmer firmware upgrade.

The programmer accepts the sealed package either from its main page (WinUSB
commands) or from the Bootloader USB disk (hold SW2 while powering up or while
pressing reset). Either way the Bootloader authenticates, decrypts and installs
it, then writes update/result.txt, available from the app or the returning Bootloader disk.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
import struct
import time

from firmware_package import DEVICE_HINT, burn_code
from image_reader import RemoteImageRejected
from probe_device import (FW_REJECT_BOOTLOADER, FW_REJECT_BUSY, FW_REJECT_KEY, FW_REJECT_NOT_MAIN,
                          FirmwareUpdateRejected, FirmwareUpdateUnsupported)


BOOT_VID = 0x28E9
BOOT_PID = 0x128F
BOOT_SEALED_BCD = 0x0200  # Bootloaders that decrypt sealed firmware report this bcdDevice.
# SCSI standard INQUIRY fields supplied by the sealed Bootloader itself.
BOOT_INQUIRY = (b"NXWRITER", b"NXBL-SEALED-UPD1", b"2.00")
PACKAGE_NAME = "DAPlink.nxu"
STAGING_NAME = "DAPlink.nxt"
RESULT_NAME = "result.txt"
RESULT_DEVICE_PATH = "/update/" + RESULT_NAME
RESULT_LIMIT = 128
RESULT_PATTERN = re.compile(r"NXBL-SEALED-UPD1 (?:OK ([0-9A-F]{8})|ERR ([0-9]+))")
RESULT_TEXT = {
    2: "烧录器未开启读保护（RDP）或镜像密钥记录无效（ERR 2）。升级包已丢弃，原固件未改动。"
       "请联系供应商核查烧录器的读保护和出厂密钥记录",
    3: "升级包认证失败（不是本批烧录器的固件或文件已损坏），已丢弃，原固件未改动",
    4: "Bootloader 读取升级包失败，下次开机会重试",
    5: "写入主程序失败，请让烧录器进入升级界面后重新升级",
    6: "烧录器未开启读保护（RDP，ERR 6），请联系供应商核查烧录器的读保护配置",
    7: "烧录器的选项字节无效（OBERR，ERR 7），请联系供应商检查选项字节",
    8: "烧录器的出厂密钥记录无效（ERR 8），请联系供应商重新配置镜像密钥",
}
OLD_SERVER_TEXT = "镜像服务版本过旧，不支持升级固件，请联系发布方更新镜像服务"
NO_KEY_TEXT = "烧录器未开启读保护或镜像密钥记录无效，无法解密升级固件，请联系供应商"
OLD_BOOT_TEXT = "烧录器的 Bootloader 不支持加密升级，需要先在工位用 SWD 更新 Bootloader"


class UpgradeError(RuntimeError):
    """The upgrade stopped; the message is meant for the customer's log."""


@dataclass
class AppTarget:
    device: object


@dataclass(frozen=True)
class DiskTarget:
    root: Path       # Customer-visible mount point
    path: Path       # Windows volume GUID path, or Linux mount point
    devnum: int | None = None  # Linux st_dev, used to pin the opened mount
    serial: str | None = None


def _usb_serial(value):
    # Both the Bootloader and main application use the same 12 hex UID digits.
    return value.decode("ascii").upper() if re.fullmatch(rb"[0-9a-fA-F]{12}", value) else None


def _windows_descriptor(data):
    """Parse STORAGE_DEVICE_DESCRIPTOR. All string offsets refer to this reply."""
    if len(data) < 36:
        return None
    size = struct.unpack_from("<I", data, 4)[0]
    vendor, product, revision, serial, bus = struct.unpack_from("<5I", data, 12)
    if not 36 <= size <= len(data) or bus != 7 or data[8] != 0:  # BusTypeUsb, direct-access disk
        return None

    def field(offset):
        end = data.find(b"\0", offset, size) if 36 <= offset < size else -1
        return data[offset:end].rstrip(b" ") if end >= 0 else b""

    if tuple(map(field, (vendor, product, revision))) == BOOT_INQUIRY:
        return BOOT_INQUIRY, _usb_serial(field(serial))
    return None


@contextmanager
def _windows_volume(path, access):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.DeviceIoControl.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                       wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                       wintypes.LPVOID)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateFileW(str(path).rstrip(chr(92)), access, 3, None, 3, 0, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())

    def control(code, payload=None, output_size=0):
        returned = wintypes.DWORD()
        output = ctypes.create_string_buffer(output_size) if output_size else None
        if not kernel.DeviceIoControl(handle, code, payload, len(payload) if payload else 0,
                                      output, output_size, ctypes.byref(returned), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return output.raw[:returned.value] if output else b""

    try:
        yield control
    finally:
        kernel.CloseHandle(handle)


def _windows_target(root):
    import ctypes

    # Query and subsequently write/eject by GUID, never by a reusable drive letter.
    guid = ctypes.create_unicode_buffer(64)
    if not ctypes.windll.kernel32.GetVolumeNameForVolumeMountPointW(str(root), guid, len(guid)):
        return None
    path = Path(guid.value)
    with _windows_volume(path, 0) as control:
        identity = _windows_descriptor(control(0x002D1400, bytes(12), 4096))  # IOCTL_STORAGE_QUERY_PROPERTY
    if identity:
        return DiskTarget(root, path, serial=identity[1])


def _linux_identity(block):
    if (block / "partition").exists():
        block = block.parent
    device = (block / "device").resolve(strict=True)
    if tuple((device / name).read_bytes().strip() for name in ("vendor", "model", "rev")) != BOOT_INQUIRY:
        return None
    for parent in device.parents:
        if (parent / "idVendor").is_file():
            if ((parent / "idVendor").read_bytes().strip().lower() == b"28e9" and
                    (parent / "idProduct").read_bytes().strip().lower() == b"128f"):
                serial = (parent / "serial").read_bytes().strip() if (parent / "serial").is_file() else b""
                return BOOT_INQUIRY, _usb_serial(serial)
            break
    return None


def _removable_roots():
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        mask = kernel32.GetLogicalDrives()
        roots = []
        for index in range(26):
            root = f"{chr(65 + index)}:\\"
            if mask & (1 << index) and kernel32.GetDriveTypeW(root) == 2:  # DRIVE_REMOVABLE
                roots.append(Path(root))
        return roots
    roots = []
    try:
        with open("/proc/mounts", encoding="utf-8") as mounts:
            for line in mounts:
                fields = line.split()
                if len(fields) >= 3 and fields[2] in ("vfat", "msdos", "exfat"):
                    roots.append(Path(fields[1].replace("\\040", " ")))
    except OSError:
        pass
    return roots


def programmer_volumes():
    """Only mounted disks whose own storage device advertises sealed update support."""
    targets = []
    for root in _removable_roots():
        try:
            if os.name == "nt":
                target = _windows_target(root)
            else:
                dev = root.stat().st_dev
                block = Path(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}").resolve(strict=True)
                identity = _linux_identity(block)
                target = DiskTarget(root, root, dev, identity[1]) if identity else None
            if target:
                targets.append(target)
        except OSError:
            continue  # Detached/unreadable volumes are never write candidates.
    return targets


def bootloader_versions():
    """bcdDevice of each programmer in Bootloader USB-disk mode, or None if USB can't be listed."""
    try:
        import libusb_package
        import usb.core

        found = usb.core.find(find_all=True, idVendor=BOOT_VID, idProduct=BOOT_PID,
                              backend=libusb_package.get_libusb1_backend())
        return [device.bcdDevice for device in found]
    except Exception:
        return None


def _close(device):
    try:
        device.disconnect()
    except Exception:
        pass  # A stale handle must not hide the upgrade result.


def find_target(device_factory, volumes=programmer_volumes, boot_versions=bootloader_versions):
    """Pick the programmer to upgrade, or raise UpgradeError with the customer hint."""
    device = device_factory()
    try:
        device.connect()
    except Exception:
        _close(device)
    else:
        try:
            state = device.firmware_update_state()
        except FirmwareUpdateUnsupported:
            _close(device)
            raise UpgradeError("当前烧录器主程序不支持在主界面升级，请进入升级界面后重试。" + DEVICE_HINT) from None
        except (RuntimeError, OSError) as exc:
            _close(device)
            raise UpgradeError("读取烧录器升级状态失败。" + DEVICE_HINT) from exc
        if not state["main_page"]:
            _close(device)
            raise UpgradeError(DEVICE_HINT)
        if not state["bootloader"]:
            _close(device)
            raise UpgradeError(OLD_BOOT_TEXT)
        if not state["key"]:
            _close(device)
            raise UpgradeError(NO_KEY_TEXT)
        return AppTarget(device)

    targets = volumes()
    if len(targets) > 1:
        raise UpgradeError("检测到多个烧录器升级界面U盘，请只连接一台烧录器后重试。" + DEVICE_HINT)
    if targets and isinstance(targets[0], DiskTarget):
        return targets[0]
    # USB enumeration can explain an unavailable volume, never authorize one.
    versions = boot_versions()
    if versions and all(version < BOOT_SEALED_BCD for version in versions):
        raise UpgradeError(OLD_BOOT_TEXT)
    if versions:
        raise UpgradeError("已检测到烧录器升级界面，但无法确认对应的U盘，未写入。" + DEVICE_HINT)
    raise UpgradeError(DEVICE_HINT)


@contextmanager
def _pinned_mount(target):
    if target.devnum is None:  # Windows: path is a stable volume GUID.
        yield target.path
        return
    fd = os.open(target.path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_dev != target.devnum:
            raise UpgradeError("烧录器升级界面U盘已更换，未写入。" + DEVICE_HINT)
        yield Path(f"/proc/self/fd/{fd}")  # Do not follow a reused mount point after unplug.
    finally:
        os.close(fd)


def install_to_disk(root, package):
    """Write the sealed package to the Bootloader disk; staging keeps a partial copy out."""
    update = Path(root) / "update"
    try:
        update.mkdir(exist_ok=True)
        staging = update / STAGING_NAME
        staging.unlink(missing_ok=True)
        with open(staging, "xb") as output:
            output.write(package)
            output.flush()
            os.fsync(output.fileno())
        if staging.read_bytes() != package:
            raise UpgradeError("写入升级界面U盘后回读校验失败")
        (update / RESULT_NAME).unlink(missing_ok=True)
        os.replace(staging, update / PACKAGE_NAME)
    except OSError as exc:
        raise UpgradeError(f"写入升级界面U盘失败（{exc}）") from exc


def eject_volume(root):
    """Ask Windows to eject the disk; the Bootloader restarts when it is ejected."""
    if os.name != "nt":
        os.sync()
        return False
    try:
        with _windows_volume(root, 0xC0000000) as control:
            if not _windows_descriptor(control(0x002D1400, bytes(12), 4096)):
                return False
            for attempt in range(10):
                try:
                    control(0x00090018)  # FSCTL_LOCK_VOLUME
                    break
                except OSError:
                    if attempt == 9:
                        return False
                    time.sleep(0.3)
            control(0x00090020)  # FSCTL_DISMOUNT_VOLUME
            control(0x002D4804, b"\0")  # IOCTL_STORAGE_MEDIA_REMOVAL
            control(0x002D4808)  # IOCTL_STORAGE_EJECT_MEDIA -> SCSI START STOP UNIT
        return True
    except OSError:
        return False


def parse_result(data):
    if len(data) > RESULT_LIMIT:
        raise UpgradeError("升级结果文件过大，格式无效，请查看烧录器屏幕")
    match = RESULT_PATTERN.fullmatch(data.decode("ascii", errors="replace").strip())
    if not match:
        raise UpgradeError("升级结果文件格式无效，请查看烧录器屏幕")
    if match.group(1):
        return int(match.group(1), 16)
    code = int(match.group(2))
    raise UpgradeError("升级失败：" + RESULT_TEXT.get(code, f"Bootloader 返回错误 {code}"))


def _disk_result(target, volumes):
    """Read only from the verified volume where install_to_disk cleared the old report."""
    try:
        candidates = volumes()
        if len(candidates) != 1 or not isinstance(candidates[0], DiskTarget):
            return None
        disk = candidates[0]
        if disk.serial != target.serial:
            return None
        if target.devnum is None:
            # Windows volume GUID, not the drive letter.
            if disk.devnum is not None or disk.path != target.path:
                return None
        elif disk.devnum is None or not target.serial:
            # Linux mount points and device numbers may be reused after unplug.
            return None
        with _pinned_mount(disk) as root, (root / "update" / RESULT_NAME).open("rb") as report:
            return report.read(RESULT_LIMIT + 1)
    except (OSError, UpgradeError):
        return None  # Not mounted yet, changed during open, or report not available.


def wait_result(device_factory, timeout, *, identity=None, disk=None, volumes=programmer_volumes,
                sleep=time.sleep, clock=time.monotonic, poll=1.5):
    """Wait for a receipt from the returning programmer, without resending the package."""
    deadline = clock() + timeout
    if disk is not None:
        identity = ("serial", disk.serial) if disk.serial else None
    reconnected = False
    while clock() < deadline:
        sleep(poll)
        if disk is not None:
            data = _disk_result(disk, volumes)
            if data is not None:
                return parse_result(data)
            if identity is None:
                continue  # No serial links this disk to an app.
        device = device_factory()
        if identity is not None:
            device.identity = identity  # DAPLinkDevice.connect filters by serial or port.
        try:
            try:
                device.connect()
                reconnected = True
                data = device.pull_bytes(RESULT_DEVICE_PATH, RESULT_LIMIT)
            except (RuntimeError, OSError):
                continue  # Re-enumeration, BUSY or result not yet readable. Never resend the package.
            except ValueError as exc:
                raise UpgradeError("升级结果文件格式无效，请查看烧录器屏幕") from exc
            return parse_result(data)
        finally:
            _close(device)
    reason = "烧录器已重新连接，但等待升级结果超时" if reconnected else "等待烧录器重新连接超时"
    if disk is not None:
        reason = "等待所选烧录器返回本次升级结果超时"
    raise UpgradeError(reason + "，请查看烧录器屏幕上的升级结果")


def upgrade_firmware(reader, code, device_factory, log, *, progress=None,
                     volumes=programmer_volumes, boot_versions=bootloader_versions,
                     eject=eject_volume, sleep=time.sleep, clock=time.monotonic):
    """Run the whole upgrade and return the installed 烧录码. log receives customer text."""
    log("正在检查烧录器…")
    target = find_target(device_factory, volumes, boot_versions)
    try:
        log("烧录器处于主界面。" if isinstance(target, AppTarget) else f"找到升级界面U盘 {target.root}。")
        log("正在从服务器提取升级固件…")
        try:
            package, info = reader.download_firmware(code)
        except RemoteImageRejected as exc:
            if exc.status == 404 and str(exc) == "未知的镜像服务接口":
                raise UpgradeError(OLD_SERVER_TEXT) from exc
            raise
        expected = info["checksum"]
        log(f"已提取升级固件 {info['name']}，烧录码 {burn_code(expected)}，{info['size']} 字节。")
        identity = None
        if isinstance(target, AppTarget):
            log("正在写入烧录器…")
            try:
                target.device.push_firmware_update(package, progress)
            except FirmwareUpdateRejected as exc:
                if exc.reason in (FW_REJECT_NOT_MAIN, FW_REJECT_BUSY):
                    raise UpgradeError(DEVICE_HINT) from exc
                if exc.reason == FW_REJECT_BOOTLOADER:
                    raise UpgradeError(OLD_BOOT_TEXT) from exc
                if exc.reason == FW_REJECT_KEY:
                    raise UpgradeError(NO_KEY_TEXT) from exc
                raise UpgradeError(f"烧录器拒绝升级：{exc}") from exc
            identity = getattr(target.device, "identity", None)
            _close(target.device)
            log("烧录器已接收升级包，正在重启并写入新固件，请勿断电…")
            timeout = 90
        else:
            log("正在写入升级界面U盘…")
            if volumes() != [target]:
                raise UpgradeError("烧录器升级界面U盘已断开或更换，未写入。" + DEVICE_HINT)
            with _pinned_mount(target) as root:
                install_to_disk(root, package)
            if eject(target.path):
                log("已弹出U盘，烧录器正在重启并写入新固件，请勿断电…")
                timeout = 90
            else:
                log("请先在系统中安全弹出烧录器U盘，再松开SW2；如未自动重启，按一次复位键，期间请勿断电…")
                timeout = 180
        installed = wait_result(device_factory, timeout, identity=identity,
                                disk=target if isinstance(target, DiskTarget) else None, volumes=volumes,
                                sleep=sleep, clock=clock)
        if installed != expected:
            raise UpgradeError(f"烧录器写入的烧录码 {burn_code(installed)} 与服务器记录 "
                               f"{burn_code(expected)} 不一致，请查看烧录器屏幕")
        log(f"升级成功，烧录码 {burn_code(installed)}。")
        return installed
    finally:
        if isinstance(target, AppTarget):
            _close(target.device)
