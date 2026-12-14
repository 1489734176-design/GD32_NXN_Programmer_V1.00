"""Portable copy of one saved programmer slot, including its referenced files."""
from dataclasses import dataclass
from hashlib import sha256
import base64
import json
import re
import struct

from image_tool import IMAGE_FW_MAX, IMAGE_SLOTS, sum32


MAX_PACKAGE_BYTES = 160 * 1024
_PREFIX = struct.Struct('<4sI')
_MAGIC = b'RIM1'
_MAX_MANIFEST = 4096
_ASSETS = ('program', 'algorithm', 'opt')

NOTE_MAX_BYTES = 1170  # NXNF v2，兼容原 594 字节短说明
_NOTE_MAGIC = b'NXNF'


def note_payload(value):
    """Decode and check the optional base64 note bank carried in a summary."""
    if not isinstance(value, str) or len(value) > 4 * ((NOTE_MAX_BYTES + 2) // 3):
        raise ValueError('镜像备注格式无效')
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError('镜像备注格式无效') from exc
    if not 1 <= len(raw) <= NOTE_MAX_BYTES or raw[:4] != _NOTE_MAGIC:
        raise ValueError('镜像备注内容无效')
    return raw


def _integer(value, low, high, field):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'镜像字段 {field} 必须是 {low}–{high} 的整数')


def _text(value, limit, field):
    if not isinstance(value, str) or len(value) > limit or any(not ' ' <= c <= '~' for c in value):
        raise ValueError(f'镜像字段 {field} 必须是最多 {limit} 个可打印 ASCII 字符')


def validate_filename(name):
    _text(name, 31, '文件名')
    reserved = r'(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])'
    if (not name or name.endswith(('.', ' ')) or any(c in '/\\:*?"<>|' for c in name)
            or re.fullmatch(reserved, name.partition('.')[0].rstrip(), re.I)):
        raise ValueError('镜像文件名无效')


def _validate_settings(slot, chip, desc, program_name, algorithm_name, channel_b,
                       quota_enabled, quota_remaining):
    _integer(slot, 0, IMAGE_SLOTS - 1, '镜像号')
    _text(chip, 16, '芯片')
    _text(desc, 24, '说明')
    validate_filename(program_name)
    validate_filename(algorithm_name)
    if channel_b is not None and type(channel_b) is not bool:
        raise ValueError('镜像通道设置无效')
    if type(quota_enabled) is not bool:
        raise ValueError('镜像烧录次数开关无效')
    _integer(quota_remaining, 0, 100000 if quota_enabled else 0, '离线烧录余量')


def validate_summary(info, *, require_digests=True):
    """Accept publication fields alongside device metadata (e.g. the service revision)."""
    if not isinstance(info, dict):
        raise ValueError('镜像信息格式无效')
    try:
        _validate_settings(*(info[k] for k in ('slot', 'chip', 'desc', 'program_name',
                            'algorithm_name', 'channel_b', 'quota_enabled', 'quota_remaining')))
        _integer(info['checksum'], 0, 0xFFFFFFFF, 'SUM32')
        for name, low, high in (('program', 1, IMAGE_FW_MAX), ('algorithm', 68, 2048), ('opt', 0, 128)):
            size = info[name + '_size']
            _integer(size, low, high, name + '_size')
            digest = info[name + '_sha256']
            if digest is None and (size == 0 or not require_digests):
                continue
            if not size or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
                raise ValueError(f'镜像 {name} 的 SHA-256 无效')
        if info.get('note') is not None:
            note_payload(info['note'])
    except KeyError as exc:
        raise ValueError(f'镜像信息缺少字段 {exc.args[0]}') from exc


@dataclass(frozen=True)
class RemoteImage:
    slot: int
    chip: str
    desc: str
    program_name: str
    algorithm_name: str
    channel_b: bool | None
    quota_enabled: bool
    quota_remaining: int
    program: bytes
    algorithm: bytes
    opt: bytes | None = None
    note: bytes | None = None

    def __post_init__(self):
        _validate_settings(self.slot, self.chip, self.desc, self.program_name, self.algorithm_name,
                           self.channel_b, self.quota_enabled, self.quota_remaining)
        if not isinstance(self.program, bytes) or not 1 <= len(self.program) <= IMAGE_FW_MAX:
            raise ValueError('镜像主程序长度无效')
        if not isinstance(self.algorithm, bytes) or not 68 <= len(self.algorithm) <= 2048:
            raise ValueError('镜像算法长度无效')
        # flash_blob.h stores the machine-code size in the fourteenth 32-bit word.
        blob_size, = struct.unpack_from('<I', self.algorithm, 52)
        header_size = len(self.algorithm) - blob_size
        if not blob_size or header_size not in (56, 68):
            raise ValueError('镜像算法头与文件长度不匹配')
        if self.opt is not None:
            if header_size != 68 or not isinstance(self.opt, bytes):
                raise ValueError('镜像算法不支持该 OPT')
            entry, address, capacity = struct.unpack_from('<III', self.algorithm, 56)
            if not entry or not address or not 1 <= len(self.opt) <= capacity <= 128:
                raise ValueError('镜像 OPT 与算法中声明的参数不匹配')
        if self.note is not None:
            if (not isinstance(self.note, bytes) or not 1 <= len(self.note) <= NOTE_MAX_BYTES
                    or self.note[:4] != _NOTE_MAGIC):
                raise ValueError('镜像备注长度无效')

    def summary(self):
        info = dict(slot=self.slot, chip=self.chip, desc=self.desc, program_name=self.program_name,
                    algorithm_name=self.algorithm_name, channel_b=self.channel_b,
                    quota_enabled=self.quota_enabled, quota_remaining=self.quota_remaining,
                    checksum=sum32(self.program))
        for name in _ASSETS:
            data = getattr(self, name)
            info[name + '_size'] = len(data) if data is not None else 0
            info[name + '_sha256'] = sha256(data).hexdigest() if data is not None else None
        if self.note is not None:
            info['note'] = base64.b64encode(self.note).decode('ascii')
        return info

    def encode(self):
        manifest = json.dumps(self.summary(), separators=(',', ':')).encode('ascii')
        return (_PREFIX.pack(_MAGIC, len(manifest)) + manifest + self.program +
                self.algorithm + (self.opt or b''))

    @classmethod
    def decode(cls, data):
        if not isinstance(data, bytes) or not _PREFIX.size <= len(data) <= MAX_PACKAGE_BYTES:
            raise ValueError('镜像包长度无效')
        magic, size = _PREFIX.unpack_from(data)
        offset = _PREFIX.size + size
        if magic != _MAGIC or not 0 < size <= _MAX_MANIFEST or offset > len(data):
            raise ValueError('镜像包格式或版本无效')
        try:
            info = json.loads(data[_PREFIX.size:offset].decode('ascii'))
        except (ValueError, RecursionError) as exc:
            raise ValueError('镜像包清单无效') from exc
        validate_summary(info)
        payloads = {}
        for name in _ASSETS:
            end = offset + info[name + '_size']
            chunk = data[offset:end]
            if end > len(data) or (chunk and sha256(chunk).hexdigest() != info[name + '_sha256']):
                raise ValueError(f'镜像包 {name} 文件不完整或校验失败')
            payloads[name] = chunk or None
            offset = end
        if offset != len(data) or sum32(payloads['program']) != info['checksum']:
            raise ValueError('镜像包长度或主程序 SUM32 校验失败')
        note = note_payload(info['note']) if info.get('note') else None
        return cls(info['slot'], info['chip'], info['desc'], info['program_name'], info['algorithm_name'],
                   info['channel_b'], info['quota_enabled'], info['quota_remaining'], **payloads, note=note)
