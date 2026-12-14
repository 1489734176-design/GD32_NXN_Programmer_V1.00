"""Full writer only: authorize a reset of the confirmed programmer's burn storage."""
import hmac
from pathlib import Path
import re
import struct
import sys
import time

from image_tool import IMAGE_ID_NONE
from probe_device import STATUS_BUSY, STATUS_ERR, STATUS_OK
from publisher_secret import load_sealing_key


CHALLENGE = b'\x20'
EXECUTE = b'\x21'
DOMAIN = b'NX Writer storage wipe v1'
LOGO = Path(__file__).with_name('boot_logo.bin')
LOGO_DEST = '0:/system/boot_logo.bin'
RECEIPT = '0:/system/wipe.ok'


class WipeError(RuntimeError):
    pass


def serial_for_confirmation(identity):
    if (not isinstance(identity, tuple) or len(identity) != 2 or identity[0] != 'serial'
            or not isinstance(identity[1], str) or not re.fullmatch(r'[0-9a-fA-F]{12}', identity[1])):
        raise WipeError('无法确认烧录器序列号，未执行清空。请重新连接目标烧录器。')
    return identity[1].upper()


def _read_logo():
    # Check the bundled resource before authorizing anything irreversible.
    try:
        if getattr(sys, 'frozen', False):
            from writer_resources import read_resource
            data = read_resource('boot_logo.bin')
        else:
            data = LOGO.read_bytes()
    except (OSError, ValueError) as exc:
        raise WipeError('无法读取随附的开机 Logo，未发送清空命令。') from exc
    if data[:4] == b'NXN1' and len(data) >= 48:
        rle, w, h, cw, ch, stride = struct.unpack_from('<6H', data, 4)
        if (rle and 0 < w <= 240 and h > 0 and 0 < cw <= 240 and ch > 0 and h + 16 + ch <= 320
                and (cw + 7) // 8 <= stride <= 24 and len(data) == 48 + rle + ch * stride):
            return data
    raise WipeError('随附的开机 Logo 格式无效，未发送清空命令。')


def _check_handle(device, identity):
    if (not device.is_connected() or device.identity != identity or device._identity(device.dev) != identity):
        raise WipeError('烧录器连接或序列号已改变，已停止操作。')


def _authorize_once(device):
    key = load_sealing_key()
    reply = device._send_cmd(CHALLENGE)
    busy = '烧录器正忙，请返回烧录器主界面并结束传输后重试。'
    if reply == bytes([STATUS_BUSY]):
        raise WipeError(busy)
    if len(reply) != 33 or reply[0] != STATUS_OK:
        raise WipeError('未收到清空认证挑战。请检查主程序版本、Bootloader 配对和读保护。')
    nonce = reply[1:]
    proof = hmac.digest(key, DOMAIN + nonce, 'sha256')
    unknown = '清空命令未收到有效确认，可能已执行。请勿断电，查看烧录器屏幕；不会自动重发。'
    try:
        reply = device._send_cmd(EXECUTE + proof)
    except (OSError, RuntimeError) as exc:
        raise WipeError(unknown) from exc
    if reply == bytes([STATUS_BUSY]):
        raise WipeError(busy)
    if reply == bytes([STATUS_ERR]):
        raise WipeError('烧录器拒绝了清空授权。请检查发布密钥是否配对。')
    if reply != bytes([STATUS_OK]):
        raise WipeError(unknown)
    return nonce


def _wait_for_restart(device, identity, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(1)
        # connect() only opens devices matching its retained identity. Never
        # reconnect using an unpinned search, even if another board is present.
        if device.identity != identity:
            raise WipeError('烧录器序列号已改变，无法确认清空结果。')
        try:
            device.connect()
        except (OSError, RuntimeError, ValueError):
            continue
        try:
            _check_handle(device, identity)
        except (OSError, RuntimeError, ValueError) as exc:
            device.disconnect()  # Never return an unverified handle to the main window.
            raise WipeError('无法验证重连烧录器的序列号，未写入开机 Logo。') from exc
        try:
            # The pre-reset application replies BUSY to *all* commands once it
            # accepts EXECUTE. A successful connect() alone is not a reboot.
            if device.firmware_update_state()['main_page']:
                return
        except (OSError, RuntimeError):
            pass
        device.disconnect()
    raise WipeError('清空命令已确认，但等待同一烧录器返回主界面超时。请查看设备屏幕并检查 USB 连接。')


def _verify_empty(device, nonce):
    # Empty files and indices can predate a failed wipe. The firmware records
    # this exact challenge only after erase, format and both internal resets.
    try:
        receipt = device.pull_bytes(RECEIPT, len(nonce))
    except (RuntimeError, OSError, ValueError) as exc:
        raise WipeError('无法读取本次清空回执') from exc
    if receipt != nonce:
        raise WipeError('清空回执长度或内容与本次请求不符')
    info = device.image_info()
    if info['flags'] or info['current'] != IMAGE_ID_NONE or info['seq']:
        raise WipeError('镜像索引未清空或已损坏')
    quota = device.get_burn_quota()
    if quota['fault'] or quota['enabled'] or quota['remaining']:
        raise WipeError('烧录次数账本未正确初始化')
    # storage_wipe creates seven directories. The new empty ledger has a .chk
    # mirror but no .dat catalog or logo. FAT may return upper-case short names.
    layout = {
        '0:/': {('DIR', 'download'), ('DIR', 'system'), ('DIR', 'update')},
        '0:/download/': {('DIR', n) for n in ('bin', 'firmware', 'note', 'name')},
        '0:/system/': {('FILE', 'burnquota.chk'), ('FILE', 'wipe.ok')}, '0:/update/': set(),
        **{'0:/download/' + n + '/': set() for n in ('bin', 'firmware', 'note', 'name')},
    }
    for path, expected in layout.items():
        if {(kind, name.lower()) for kind, name in device.list_dir(path)} != expected:
            raise WipeError(f'目录 {path} 未正确重建或含残留文件')
    space = device.get_free()
    total, free = space['total_kb'], space['free_kb']
    # GET_FREE reports the FAT data area, not the raw 16 MiB (includes the
    # image banks). Seven directories and the ledger each occupy one cluster.
    if not (15 * 1024 <= total <= 16 * 1024 and 0 <= total - free <= 128):
        raise WipeError(f'文件系统容量异常（可用 {free} / {total} KiB）')


def wipe_storage(device, identity, log, *, timeout=15 * 60):
    """Called only after confirmation for identity. No mutating command is retried."""
    serial = serial_for_confirmation(identity)
    logo = _read_logo()
    with device._command_lock:
        _check_handle(device, identity)
        log(f'正在验证烧录器 {serial} 的清空授权…')
        nonce = _authorize_once(device)
        log(f'烧录器 {serial} 正在清空存储，请勿断电。正在等待设备重启…')
        device.disconnect()  # Leaves the serial pinned.
        _wait_for_restart(device, identity, timeout)
        log('原烧录器已返回，正在校验本次清空回执、镜像、次数账本和文件系统…')
        try:
            _verify_empty(device, nonce)
        except (OSError, RuntimeError, ValueError) as exc:
            raise WipeError(f'烧录器已重启，但清空结果未通过校验：{exc}。未写入开机 Logo。') from exc
        log('空存储已校验，正在恢复开机 Logo…')
        try:
            if (device.push_bytes(LOGO_DEST, logo) != len(logo)
                    or device.pull_bytes(LOGO_DEST, len(logo)) != logo):
                raise WipeError('写入长度或回读内容不一致')
        except (OSError, RuntimeError, ValueError) as exc:
            raise WipeError(f'存储已清空并校验，但开机 Logo 未确认恢复：{exc}。') from exc
