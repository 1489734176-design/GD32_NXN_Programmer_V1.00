"""Publisher-only authorization and physical disk selection for Windows Explorer."""
from dataclasses import replace
import hmac
import os
import re
import struct
import time
from uuid import UUID

from firmware_upgrade import (BOOT_PID, BOOT_VID, _windows_descriptor, _windows_volume,
                              programmer_volumes)
from probe_device import STATUS_BUSY, STATUS_ERR, STATUS_OK
from publisher_secret import load_sealing_key


CHALLENGE = b"\x1e"
OPEN = b"\x1f"
DOMAIN = b"NX Writer maintenance disk v1"
DISK_INTERFACE = UUID("53f56307-b6bf-11d0-94f2-00a0c91efb8b")


class DiskError(RuntimeError):
    pass


class DiskGone(DiskError):
    """The previous disk session no longer identifies a mounted volume."""


def _request(device, cmd, size):
    reply = device._send_cmd(cmd)
    if reply == bytes([STATUS_BUSY]):
        raise DiskError("烧录器正忙，请回到主界面并结束传输后重试。")
    if reply == bytes([STATUS_ERR, 1]):
        raise DiskError("出厂版 Bootloader 不提供U盘。")
    if len(reply) != 1 + size or reply[0] != STATUS_OK:
        if cmd == CHALLENGE:
            raise DiskError("烧录器未返回有效的U盘认证挑战，请检查固件版本并回到主界面。")
        raise DiskError("烧录器未确认打开U盘，请检查发布密钥与烧录器固件。")
    return reply[1:]


def _disk_number(control):
    data = control(0x002D1080, None, 12)  # IOCTL_STORAGE_GET_DEVICE_NUMBER
    if len(data) == 12:
        kind, number, _partition = struct.unpack("<III", data)
        if kind == 7 and number != 0xFFFFFFFF:  # FILE_DEVICE_DISK
            return number
    return None


def _usb_disk_numbers(serial):
    """Disk interfaces below this *specific* Bootloader USB devnode, not all USB disks."""
    import ctypes as ct
    from ctypes import wintypes as wt

    cm = ct.WinDLL("cfgmgr32")
    node = wt.DWORD()
    instance = rf"USB\VID_{BOOT_VID:04X}&PID_{BOOT_PID:04X}\{serial}"
    if cm.CM_Locate_DevNodeW(ct.byref(node), instance, 0) != 0:
        return set()
    guid = ct.create_string_buffer(DISK_INTERFACE.bytes_le)
    nodes = [node.value]
    numbers = set()
    # Each node can expose zero or more present GUID_DEVINTERFACE_DISK interfaces.
    while nodes:
        parent = nodes.pop()
        child = wt.DWORD()
        rc = cm.CM_Get_Child(ct.byref(child), parent, 0)
        while rc == 0:
            nodes.append(child.value)
            rc = cm.CM_Get_Sibling(ct.byref(child), child.value, 0)
        name = ct.create_unicode_buffer(200)  # MAX_DEVICE_ID_LEN
        if cm.CM_Get_Device_IDW(parent, name, len(name), 0) != 0:
            return set()
        size = wt.DWORD()
        if cm.CM_Get_Device_Interface_List_SizeW(ct.byref(size), guid, name, 0) != 0:
            return set()
        paths = ct.create_unicode_buffer(size.value)
        if cm.CM_Get_Device_Interface_ListW(guid, name, paths, len(paths), 0) != 0:
            return set()
        for path in paths[:].rstrip("\0").split("\0"):
            if path:
                with _windows_volume(path, 0) as control:
                    number = _disk_number(control)
                    if number is None:
                        return set()
                    numbers.add(number)
    return numbers


def _same_device(control, serial):
    identity = _windows_descriptor(control(0x002D1400, bytes(12), 4096))
    if identity is None:
        return False
    if identity[1] is not None:
        return identity[1] == serial
    # Some USBSTOR drivers omit the serial from STORAGE_DEVICE_DESCRIPTOR.
    # Link the already-open volume to the exact VID/PID/serial through its physical disk.
    number = _disk_number(control)
    return number is not None and _usb_disk_numbers(serial) == {number}


def _matching_disk(serial):
    matches = []
    for disk in programmer_volumes():
        if disk.serial is not None and disk.serial != serial:
            continue
        try:
            with _windows_volume(disk.path, 0) as control:
                if _same_device(control, serial):
                    matches.append(replace(disk, serial=serial))
        except OSError:
            continue  # Detached, not ready, or no provable physical identity.
    if len(matches) > 1:
        raise DiskError("多个烧录器卷使用相同序列号，无法确认U盘。请只连接目标烧录器。")
    return matches[0] if matches else None


def _explore(disk):
    # ShellExecute resolves its argument after launch; never hand it a reusable letter.
    path = str(disk.path).rstrip("\\")
    guid = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    if not re.fullmatch(re.escape(r"\\?\Volume{") + guid + re.escape("}"), path, re.I | re.ASCII):
        raise DiskError("无法确认烧录器的卷路径。")
    with _windows_volume(disk.path, 0) as control:
        if not _same_device(control, disk.serial):
            raise DiskError("烧录器U盘已更换，未打开。")
        os.startfile(path + "\\", "explore")  # Folder verb; no command interpreter.


def open_disk(device, *, timeout=20):
    if os.name != "nt":
        raise DiskError("此功能需要 Windows 资源管理器。")
    with device._command_lock:
        identity = device.identity
        if (not device.is_connected() or not identity or identity[0] != "serial" or
                not re.fullmatch(r"[0-9A-Fa-f]{12}", identity[1])):
            raise DiskError("无法确认已连接烧录器的序列号，未打开U盘。")
        serial = identity[1].upper()
        if _matching_disk(serial) is not None:
            raise DiskError("切换前已存在相同序列号的U盘，请检查连接。")
        key = load_sealing_key()
        # The dedicated challenge is only issued on the idle main page.
        challenge = _request(device, CHALLENGE, 32)
        _request(device, OPEN + hmac.digest(key, DOMAIN + challenge, "sha256"), 0)
        device.disconnect()  # Release the WinUSB handle; keep the serial pin for reconnect.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        disk = _matching_disk(serial)
        if disk is not None:
            _explore(disk)
            return disk
        time.sleep(0.4)
    raise DiskError("等待烧录器U盘超时，未找到可验证的匹配卷。请查看设备屏幕并安全弹出后重试。")


def eject_disk(disk):
    current = _matching_disk(disk.serial)
    if current is None or current.path != disk.path:
        raise DiskGone("无法确认之前打开的烧录器U盘，未弹出其他设备。请检查 Windows 的安全弹出状态。")
    try:
        with _windows_volume(disk.path, 0xC0000000) as control:
            # The same verified GUID handle owns the lock, dismount and eject.
            if not _same_device(control, disk.serial):
                raise DiskError("烧录器U盘已更换，未弹出。")
            control(0x00090018)  # FSCTL_LOCK_VOLUME: do not force busy files closed
            control(0x00090020)  # FSCTL_DISMOUNT_VOLUME
            control(0x002D4804, b"\0")  # IOCTL_STORAGE_MEDIA_REMOVAL
            control(0x002D4808)  # IOCTL_STORAGE_EJECT_MEDIA
    except OSError as exc:
        raise DiskError("无法安全弹出：请关闭占用U盘的文件，重试或在 Windows 中安全弹出。") from exc
