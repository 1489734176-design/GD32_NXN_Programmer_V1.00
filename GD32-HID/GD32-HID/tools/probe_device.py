"""Shared WinUSB transport for NX Writer desktop applications."""
import os
import struct
import tempfile
import threading
from contextlib import contextmanager
from io import BytesIO

import usb.core
import usb.util
import libusb_package

from image_tool import (
    CMD_IMAGE_INFO, CMD_IMAGE_COMMIT, CMD_IMAGE_ABORT, CMD_QUOTA_PEEK,
    CMD_GET_FREE, CMD_IMAGE_GET_RECORD, CMD_SEALED_IMAGE_READY, IMAGE_TIMEOUT, IMAGE_RECORD_SIZE,
    IMAGE_SLOTS, IMAGE_FW_MAX, IMAGE_ID_NONE, IMAGE_CAP_DISPLAY_NAME, ImageCommitError, ImageTarget,
    unique_firmware_name, opt_name_for,
)

# ─── USB Protocol Constants ────────────────────────────────────────────────────

VID = 0x28E9
PID = 0x128A
CUSTOMBULK_INTERFACE = 1
EP_OUT = 0x02
EP_IN = 0x82
PACKET_SIZE = 64
MAX_DATA = 56
TIMEOUT = 5000
BURN_QUOTA_MAX = 100000  # 次数输入、设备响应和控件共用同一上限。
PREPARE_TIMEOUT = 30000  # 设备需要回读主BIN计算SUM32，大文件准备响应允许等待30秒。

CMD_LIST_DIR    = 0x01
CMD_OPEN_WRITE  = 0x02
CMD_WRITE_DATA  = 0x03
CMD_CLOSE_FILE  = 0x04
CMD_OPEN_READ   = 0x05
CMD_READ_DATA   = 0x06
CMD_DELETE_FILE = 0x07
CMD_MKDIR       = 0x08
CMD_GET_STATUS  = 0x09
CMD_RENAME      = 0x0A
CMD_STAGE_ALGORITHM = 0x0B
CMD_PREPARE_DOWNLOAD = 0x0C
CMD_GET_BURN_QUOTA = 0x0D
CMD_SET_BURN_QUOTA = 0x0E

STATUS_OK   = 0x00
STATUS_ERR  = 0x01
STATUS_BUSY = 0x02
STATUS_EOF  = 0x03

# Programmer firmware upgrade: the sealed package goes to 0:/update and the
# Bootloader installs it after the device restarts.
CMD_FW_UPDATE_STATE = 0x1B
CMD_FW_UPDATE_BEGIN = 0x1C
CMD_FW_UPDATE_COMMIT = 0x1D
FW_STATE_MAIN_PAGE = 0x01
FW_STATE_BOOTLOADER = 0x02
FW_STATE_KEY = 0x04
FW_REJECT_NOT_MAIN = 1
FW_REJECT_BOOTLOADER = 2
FW_REJECT_KEY = 3
FW_REJECT_PACKAGE = 4
FW_REJECT_STORAGE = 5
FW_REJECT_SESSION = 6
FW_REJECT_BUSY = 0x100  # Host-side code for a STATUS_BUSY reply.
FW_UPDATE_TIMEOUT = 15000  # COMMIT closes, re-reads the header and renames the package.
_FW_REJECT_TEXT = {
    FW_REJECT_NOT_MAIN: "烧录器不在主界面",
    FW_REJECT_BOOTLOADER: "烧录器的 Bootloader 不支持加密升级，需要先在工位用 SWD 更新 Bootloader",
    FW_REJECT_KEY: "烧录器未开启读保护或镜像密钥记录无效，无法解密升级固件",
    FW_REJECT_PACKAGE: "烧录器检查升级包的密文头或长度失败",
    FW_REJECT_STORAGE: "烧录器外部 Flash 写入升级包失败",
    FW_REJECT_SESSION: "升级包传输未完成",
    FW_REJECT_BUSY: "烧录器正在传输或烧录",
}


class FirmwareUpdateUnsupported(RuntimeError):
    """The running programmer application has no firmware upgrade commands."""


class FirmwareUpdateRejected(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(_FW_REJECT_TEXT.get(reason, f"烧录器拒绝升级（代码 {reason}）"))


# ─── USB Device Driver ─────────────────────────────────────────────────────────

class DAPLinkDevice:
    def __init__(self):
        self.dev = None
        self.ep_out = None
        self.ep_in = None
        self._command_lock = threading.RLock()
        self.identity = None

    def connect(self):
        with self._command_lock:
            self.disconnect()
            try:
                self._open()
                self.check_status()
                if self.identity is None:
                    self.identity = self._identity(self.dev)
            except Exception:
                self.disconnect()
                raise

    @staticmethod
    def _identity(dev):
        try:
            serial = dev.serial_number
        except (ValueError, usb.core.USBError, NotImplementedError):
            serial = None
        if serial:
            return ('serial', serial)
        if dev.port_numbers:
            return ('port', dev.bus, tuple(dev.port_numbers))
        return None

    def _open(self):
        match = (lambda d: self._identity(d) == self.identity) if self.identity else None
        self.dev = usb.core.find(idVendor=VID, idProduct=PID, custom_match=match, backend=libusb_package.get_libusb1_backend())
        if self.dev is None:
            raise ConnectionError("未找到烧录器，请检查供电和 USB 连接。")
        try:
            if self.dev.is_kernel_driver_active(CUSTOMBULK_INTERFACE):
                self.dev.detach_kernel_driver(CUSTOMBULK_INTERFACE)
        except (usb.core.USBError, NotImplementedError):
            pass
        try:
            cfg = self.dev.get_active_configuration()
        except usb.core.USBError:
            self.dev.set_configuration()
            cfg = self.dev.get_active_configuration()
        intf = cfg[(CUSTOMBULK_INTERFACE, 0)]

        self.ep_out = usb.util.find_descriptor(
            intf, custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT)
        self.ep_in = usb.util.find_descriptor(
            intf, custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN)

        if self.ep_out is None or self.ep_in is None:
            self.disconnect()
            raise RuntimeError("Endpoints not found on Interface 1. Check WinUSB driver.")

    def is_connected(self):
        return self.dev is not None and self.ep_out is not None and self.ep_in is not None

    def disconnect(self):
        with self._command_lock:
            dev = self.dev
            self.dev = self.ep_out = self.ep_in = None
            if dev is not None:
                try:
                    usb.util.dispose_resources(dev)
                except usb.core.USBError:
                    pass  # Re-enumeration can already have invalidated the handle.

    def check_status(self):
        resp = self._send_cmd(bytes([CMD_GET_STATUS]), timeout=700)
        if resp != bytes([STATUS_BUSY]) and not (len(resp) == 10 and resp[0] == STATUS_OK):
            raise ConnectionError("设备状态响应无效")

    def ensure_connection(self):
        if self.is_connected():
            try:
                self.check_status()
                return
            except OSError:
                pass
        self.connect()

    @staticmethod
    def _fix_path(path):
        git_prefix = 'C:/Program Files/Git'
        if path.startswith(git_prefix):
            path = path[len(git_prefix):]
        if path.startswith('0:'):
            return path
        return '0:' + path.lstrip('/')

    # 锁住单条USB发送/接收，确保同一指令与其响应配对。
    def _send_cmd(self, cmd_data, timeout=TIMEOUT):
        with self._command_lock:
            if not self.is_connected():
                raise ConnectionError("设备未连接")
            if cmd_data and cmd_data[0] == CMD_PREPARE_DOWNLOAD:
                response_timeout = PREPARE_TIMEOUT
            elif cmd_data and cmd_data[0] in (CMD_IMAGE_COMMIT, CMD_IMAGE_ABORT):
                response_timeout = IMAGE_TIMEOUT
            else:
                response_timeout = timeout
            try:
                self.ep_out.write(cmd_data, timeout=timeout)
                return bytes(self.ep_in.read(PACKET_SIZE, timeout=response_timeout))
            except usb.core.USBError:
                self.disconnect()  # A lost acknowledgement must not replay a write.
                raise

    def list_dir(self, path="/"):
        resp = self._send_cmd(bytes([CMD_LIST_DIR]) + self._fix_path(path).encode('utf-8'))
        if resp == bytes([STATUS_ERR]):
            raise FileNotFoundError(f"设备无法打开目录 {path}")
        if resp == bytes([STATUS_BUSY]):
            raise RuntimeError(f"烧录器正忙，无法读取目录 {path}")
        if not resp or resp[0] != STATUS_OK:
            raise RuntimeError(f"读取目录 {path} 时设备响应无效")
        data = resp[1:].decode('utf-8', errors='replace').strip()
        result = []
        for entry in data.split('\n'):
            entry = entry.strip()
            if not entry:
                continue
            if entry.endswith('/'):
                result.append(('DIR', entry[:-1]))
            else:
                result.append(('FILE', entry))
        return result

    def push(self, local_path, remote_path, callback=None):
        file_size = os.path.getsize(local_path)
        size_bytes = struct.pack('<I', file_size)
        resp = self._send_cmd(bytes([CMD_OPEN_WRITE]) + size_bytes + self._fix_path(remote_path).encode('utf-8'))
        if resp[0] != STATUS_OK:
            raise RuntimeError(f"Open write failed: {remote_path}")
        sent = 0
        with open(local_path, 'rb') as f:
            while sent < file_size:
                chunk = f.read(MAX_DATA)
                if not chunk:
                    break
                resp = self._send_cmd(bytes([CMD_WRITE_DATA]) + chunk)
                if resp[0] != STATUS_OK:
                    raise RuntimeError(f"Write error at {sent}")
                sent += len(chunk)
                if callback:
                    callback(sent, file_size)
        close_resp = self._send_cmd(bytes([CMD_CLOSE_FILE]))
        if not close_resp or close_resp[0] != STATUS_OK:
            raise RuntimeError(f"Close write failed: {remote_path}")
        if sent != file_size:
            raise RuntimeError(f"Incomplete write: {sent}/{file_size} bytes")
        return sent

    def push_bytes(self, remote_path, data: bytes) -> int:
        """Write a buffer and return its byte count only after CLOSE is confirmed."""
        payload = memoryview(data).cast('B')
        request = (bytes([CMD_OPEN_WRITE]) + struct.pack('<I', len(payload)) +
                   self._fix_path(remote_path).encode('utf-8'))
        with self._command_lock:
            resp = self._send_cmd(request)
            if resp in (bytes([STATUS_ERR]), bytes([STATUS_BUSY])):
                raise RuntimeError(f"Open write failed: {remote_path}")
            with self._close_after_transfer(remote_path):
                if resp != bytes([STATUS_OK]):
                    raise RuntimeError(f"Invalid open write response: {remote_path}")
                for offset in range(0, len(payload), MAX_DATA):
                    chunk = payload[offset:offset + MAX_DATA]
                    if self._send_cmd(bytes([CMD_WRITE_DATA]) + chunk) != bytes([STATUS_OK]):
                        raise RuntimeError(f"Write error at {offset}")
        return len(payload)

    @contextmanager
    def _open_read(self, remote_path):
        """Return the length of an open device file, or None on an explicit OPEN error."""
        resp = self._send_cmd(bytes([CMD_OPEN_READ]) + self._fix_path(remote_path).encode('utf-8'))
        if resp == bytes([STATUS_ERR]):
            yield None
            return
        if resp == bytes([STATUS_BUSY]):
            raise RuntimeError(f"烧录器正忙，无法打开 {remote_path}")
        with self._close_after_transfer(remote_path):
            if len(resp) != 5 or resp[0] != STATUS_OK:
                raise RuntimeError(f"打开 {remote_path} 时设备返回的文件长度无效")
            yield struct.unpack_from('<I', resp, 1)[0]

    @contextmanager
    def _close_after_transfer(self, remote_path):
        """Also close after malformed OPEN or failed data, preserving the original error."""
        completed = False
        try:
            yield
            completed = True
        finally:
            try:
                if self._send_cmd(bytes([CMD_CLOSE_FILE])) != bytes([STATUS_OK]):
                    raise RuntimeError(f"设备未确认关闭 {remote_path}")
            except Exception:
                if completed:
                    raise

    def file_exists(self, remote_path):
        return self.file_size(remote_path) is not None

    def file_size(self, remote_path):
        with self._open_read(remote_path) as size:
            return size

    def stage_algorithm(self, algorithm_name):
        if len(algorithm_name.encode('ascii')) > 31:  # 空名称用于取消失败的导入会话。
            raise ValueError("Algorithm filename must be 1-31 ASCII characters")
        resp = self._send_cmd(bytes([CMD_STAGE_ALGORITHM]) + algorithm_name.encode('ascii'))
        if not resp or resp[0] != STATUS_OK:
            raise RuntimeError("烧录器未接受当前芯片配置，请检查设备状态。")

    def stage_image(self, target, algorithm_name):
        resp = self._send_cmd(target.stage_request(algorithm_name))
        if resp == bytes([STATUS_BUSY]):
            raise RuntimeError("设备正忙，暂不能导入镜像。")
        if resp != bytes([STATUS_OK]):
            raise RuntimeError("设备未接受指定镜像号。请确认烧录器固件已更新。")

    def prepare_download(self, program_name, opt_required, checksum=None, channel_b=False, image=False):
        if not program_name or len(program_name.encode('ascii')) > 31:
            raise ValueError("Program filename must be 1-31 ASCII characters")
        flags = 1 if opt_required else 0
        if channel_b:
            flags |= 4
        if image:
            flags |= 8  # 必须提交之前暂存的单槽镜像，不能退化为普通导入。
        checksum_data = b''
        if checksum is not None:
            # 校验值0也是有效值，不能用真假判断；只接受无符号32位整数。
            if type(checksum) is not int or not 0 <= checksum <= 0xFFFFFFFF:
                raise ValueError("Checksum(SUM32) 必须为 0–FFFFFFFF 的整数。")
            flags |= 2
            checksum_data = struct.pack('<I', checksum)
        resp = self._send_cmd(bytes([CMD_PREPARE_DOWNLOAD, flags]) + checksum_data + program_name.encode('ascii'))
        if not resp:
            raise RuntimeError("设备准备响应为空，无法确认 Checksum(SUM32)。")
        if resp[0] == STATUS_BUSY:
            raise RuntimeError("设备正在传输或烧录，请完成后再导入。")
        if resp[0] != STATUS_OK:
            raise RuntimeError("设备拒绝导入准备，请检查程序、算法、OPT文件和 Checksum(SUM32)。")
        # 旧调用允许旧固件仅返回OK；请求校验时必须收到完整5字节及匹配的值。
        if len(resp) == 1 and checksum is None:
            return None
        if len(resp) != 5:
            raise RuntimeError("设备未返回完整 Checksum(SUM32)，请更新固件后重试。")
        actual_checksum = struct.unpack('<I', resp[1:5])[0]
        if checksum is not None and actual_checksum != checksum:
            raise RuntimeError(f"Checksum(SUM32) 不一致：上位机 {checksum:08X}，设备 {actual_checksum:08X}。")
        return actual_checksum

    @staticmethod
    # 验证设备次数响应的状态、版本、长度与范围，返回启用/异常/剩余次数字段。
    def _decode_quota(resp):
        if resp and resp[0] == STATUS_BUSY:
            raise RuntimeError("设备正在传输或烧录，请完成后再设置次数。")
        if not resp or resp[0] != STATUS_OK:
            raise RuntimeError("设备不支持次数限制或保存失败，请更新固件后重试。")
        if len(resp) != 8:
            raise RuntimeError("设备次数响应无效。")
        if resp[1] != 2:
            raise RuntimeError("设备固件不支持按固件文件独立保存次数，请更新设备固件后重试。")
        if resp[2] > 1 or resp[3] > 1:
            raise RuntimeError("设备次数响应无效。")
        remaining = struct.unpack('<I', resp[4:8])[0]
        if remaining > BURN_QUOTA_MAX or (not resp[2] and remaining):
            raise RuntimeError(f"设备剩余次数无效（应为 0–{BURN_QUOTA_MAX}）。")
        return dict(enabled=bool(resp[2]), fault=bool(resp[3]), remaining=remaining)

    @staticmethod
    def _quota_name_bytes(program_name):
        if program_name is None:
            return b''  # 不附文件名时，设备使用其当前选择的主固件。
        try:
            name = program_name.encode('ascii')
        except (AttributeError, UnicodeEncodeError) as exc:
            raise ValueError("固件文件名必须为 1–31 个 ASCII 字符。") from exc
        if (not 1 <= len(name) <= 31 or program_name in ('.', '..') or
                name[-1:] in (b'.', b' ') or
                any(c < 0x20 or c > 0x7E for c in name) or
                any(c in program_name for c in '/\\:*?"<>|')):
            raise ValueError("固件文件名无效，需为 1–31 个 ASCII 字符的文件名。")
        return name

    # 发送0x0D读取指定固件次数；省略文件名时读取设备当前选择的固件。
    def get_burn_quota(self, program_name=None):
        request = bytes([CMD_GET_BURN_QUOTA]) + self._quota_name_bytes(program_name)
        return self._decode_quota(self._send_cmd(request))

    # 发送0x0E指令设置次数并检查设备回传，取消限制时额度归零但恢复不限。
    def set_burn_quota(self, enabled, remaining, program_name=None):
        if not isinstance(remaining, int) or not 0 <= remaining <= BURN_QUOTA_MAX:
            raise ValueError(f"烧录次数必须为 0–{BURN_QUOTA_MAX}。")
        remaining = remaining if enabled else 0
        request = (bytes([CMD_SET_BURN_QUOTA, int(bool(enabled))]) + struct.pack('<I', remaining) +
                   self._quota_name_bytes(program_name))
        result = self._decode_quota(self._send_cmd(request))
        if result['fault'] or result['enabled'] != bool(enabled) or result['remaining'] != remaining:
            raise RuntimeError("设备次数保存校验失败。")
        return result

    def _read_chunks(self, remote_path, file_size, output, callback=None):
        received = 0
        while received < file_size:
            req_len = min(MAX_DATA, file_size - received)
            resp = self._send_cmd(bytes([CMD_READ_DATA, req_len]))
            if not resp or resp[0] not in (STATUS_OK, STATUS_EOF):
                raise RuntimeError(f"设备读取失败 {remote_path}（{received}/{file_size} 字节）")
            data = resp[1:]
            if not 0 < len(data) <= req_len:
                raise RuntimeError(f"设备读取数据长度无效 {remote_path}（偏移 {received}）")
            received += len(data)
            if resp[0] == STATUS_EOF and received != file_size:
                raise RuntimeError(f"设备文件提前结束 {remote_path}（{received}/{file_size} 字节）")
            output.write(data)
            if callback:
                callback(received, file_size)
        return received

    def pull_bytes(self, remote_path, maximum: int) -> bytes:
        """Read at most maximum bytes; reject a larger advertised size before READ_DATA."""
        if not isinstance(maximum, int) or maximum < 0:
            raise ValueError("maximum must be a non-negative integer")
        with self._command_lock, self._open_read(remote_path) as size:
            if size is None:
                raise RuntimeError(f"无法打开设备文件 {remote_path}")
            if size > maximum:
                raise ValueError(f"{remote_path}: {size} bytes exceeds maximum {maximum}")
            output = BytesIO()
            self._read_chunks(remote_path, size, output)
        return output.getvalue()

    def pull(self, remote_path, local_path, callback=None):
        temporary = None
        try:
            with self._open_read(remote_path) as file_size:
                if file_size is None:
                    raise RuntimeError(f"无法打开设备文件 {remote_path}")
                directory = os.path.dirname(os.path.abspath(local_path))
                with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
                    temporary = output.name
                    received = self._read_chunks(remote_path, file_size, output, callback)
            os.replace(temporary, local_path)
            temporary = None
        finally:
            if temporary is not None:
                os.unlink(temporary)
        return received

    def mkdir(self, path):
        resp = self._send_cmd(bytes([CMD_MKDIR]) + self._fix_path(path).encode('utf-8'))
        if resp[0] != STATUS_OK:
            raise RuntimeError(f"Mkdir failed: {path}")

    def rm(self, path):
        resp = self._send_cmd(bytes([CMD_DELETE_FILE]) + self._fix_path(path).encode('utf-8'))
        if resp[0] != STATUS_OK:
            raise RuntimeError(f"Delete failed: {path}")

    # ── Programmer firmware upgrade ──────────────────────────────────────

    def firmware_update_state(self):
        """Return main_page/bootloader/key flags; a busy device is not on the main page."""
        resp = self._send_cmd(bytes([CMD_FW_UPDATE_STATE]))
        if resp == bytes([STATUS_BUSY]):
            return dict(main_page=False, bootloader=True, key=True)
        if len(resp) != 2 or resp[0] != STATUS_OK:
            raise FirmwareUpdateUnsupported("烧录器主程序不支持在主界面升级")
        flags = resp[1]
        return dict(main_page=bool(flags & FW_STATE_MAIN_PAGE),
                    bootloader=bool(flags & FW_STATE_BOOTLOADER), key=bool(flags & FW_STATE_KEY))

    @staticmethod
    def _firmware_reply(resp):
        if resp == bytes([STATUS_OK]):
            return
        if resp == bytes([STATUS_BUSY]):
            raise FirmwareUpdateRejected(FW_REJECT_BUSY)
        if len(resp) == 2 and resp[0] == STATUS_ERR:
            raise FirmwareUpdateRejected(resp[1])
        raise RuntimeError("烧录器的升级应答无效")

    def push_firmware_update(self, package, callback=None):
        """Upload a sealed firmware package. After COMMIT succeeds the device restarts."""
        payload = memoryview(package).cast('B')
        with self._command_lock:
            self._firmware_reply(self._send_cmd(bytes([CMD_FW_UPDATE_BEGIN]) +
                                                struct.pack('<I', len(payload))))
            committed = False
            try:
                for offset in range(0, len(payload), MAX_DATA):
                    chunk = payload[offset:offset + MAX_DATA]
                    resp = self._send_cmd(bytes([CMD_WRITE_DATA]) + chunk)
                    if resp != bytes([STATUS_OK]):
                        raise RuntimeError(f"写入升级包失败（偏移 {offset}）")
                    if callback:
                        callback(offset + len(chunk), len(payload))
                resp = self._send_cmd(bytes([CMD_FW_UPDATE_COMMIT]), timeout=FW_UPDATE_TIMEOUT)
                self._firmware_reply(resp)
                committed = True
            finally:
                if not committed and self.is_connected():
                    try:
                        self._send_cmd(bytes([CMD_CLOSE_FILE]))  # The device deletes the partial package.
                    except Exception:
                        pass  # Keep the original transfer error.

    # ── Image task protocol ──────────────────────────────────────────────

    def check_sealed_image_support(self):
        response = self._send_cmd(bytes([CMD_SEALED_IMAGE_READY]))
        if response == bytes([STATUS_BUSY]):
            raise RuntimeError("设备正在传输或烧录")
        if response != bytes([STATUS_OK]):
            raise RuntimeError("烧录器未启用当前密封镜像，请联系发布方检查固件或配置")

    def image_info(self):
        resp = self._send_cmd(bytes([CMD_IMAGE_INFO]))
        if not resp:
            raise RuntimeError("镜像 INFO 响应为空")
        if resp[0] == STATUS_BUSY:
            raise RuntimeError("设备正在传输或烧录")
        if resp[0] != STATUS_OK:
            raise RuntimeError("设备不支持镜像功能，请升级固件")
        if len(resp) < 9:
            raise RuntimeError("镜像 INFO 响应无效")
        return dict(version=resp[1], slots=resp[2], current=resp[3],
                    flags=resp[4], seq=struct.unpack_from('<I', resp, 5)[0],
                    display_name=len(resp) >= 10 and bool(resp[9] & IMAGE_CAP_DISPLAY_NAME))

    def image_get_record(self, index):
        if not 0 <= index < IMAGE_SLOTS:
            return None
        out = bytearray()
        for offset in (0, 56):
            resp = self._send_cmd(bytes([CMD_IMAGE_GET_RECORD, index, offset]))
            if not resp or resp[0] != STATUS_OK:
                return None
            n = resp[1]
            data = resp[2:2 + n]
            if len(data) != n:
                return None
            out.extend(data)
        return bytes(out) if len(out) == IMAGE_RECORD_SIZE else None

    def image_commit(self, expected_seq, stage_crc):
        request = bytes([CMD_IMAGE_COMMIT]) + struct.pack('<II', int(expected_seq), int(stage_crc))
        resp = self._send_cmd(request)
        if not resp:
            raise RuntimeError("镜像提交响应为空")
        if resp[0] == STATUS_BUSY:
            raise RuntimeError("设备正在传输或烧录，镜像提交被拒绝")
        if resp[0] != STATUS_OK:
            raise ImageCommitError(resp[1] if len(resp) > 1 else None)
        if len(resp) < 11:
            raise RuntimeError("镜像提交响应无效")
        return dict(detail=resp[1],
                    new_seq=struct.unpack_from('<I', resp, 2)[0],
                    current=resp[6],
                    bank_crc=struct.unpack_from('<I', resp, 7)[0])

    def image_abort(self):
        resp = self._send_cmd(bytes([CMD_IMAGE_ABORT]))
        if not resp or resp[0] != STATUS_OK:
            raise RuntimeError("镜像恢复失败")
        return dict(detail=resp[1] if len(resp) > 1 else 0,
                    current=resp[2] if len(resp) > 2 else IMAGE_ID_NONE)

    def quota_peek(self, program_name):
        name = self._quota_name_bytes(program_name)
        resp = self._send_cmd(bytes([CMD_QUOTA_PEEK]) + name)
        if not resp or resp[0] != STATUS_OK or len(resp) < 7:
            return None
        return dict(enabled=bool(resp[1]), known=bool(resp[2]),
                    remaining=struct.unpack_from('<I', resp, 3)[0])

    def get_free(self):
        resp = self._send_cmd(bytes([CMD_GET_FREE]))
        if not resp or resp[0] != STATUS_OK or len(resp) < 9:
            raise RuntimeError("设备不支持剩余空间查询")
        return dict(free_kb=struct.unpack_from('<I', resp, 1)[0],
                    total_kb=struct.unpack_from('<I', resp, 5)[0])
