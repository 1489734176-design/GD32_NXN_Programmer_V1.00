"""本地固件快照和镜像打包。文件名转换仅作用于快照。"""
from dataclasses import dataclass
from io import TextIOWrapper
import os
from pathlib import Path, PureWindowsPath
import re
import sys

from intelhex import IntelHex, IntelHexError

from image_tool import unique_firmware_name
from opt_config import CHIP_ALGORITHMS
from remote_image import RemoteImage


# USER/FATFS/diskio.c 将顶部 64 KiB 留给镜像索引。
VOLUME_BYTES = 0x00FF0000
_ALGORITHMS = Path(__file__).resolve().parent / "algorithms"
_INVALID_NAME_CHARS = re.compile(r'[^ -~]|[<>:"/\\|?*]')


def _check_size(size, limit):
    if size == 0:
        raise ValueError("程序文件没有固件数据")
    if size > limit:
        raise ValueError(f"程序长度为 {size} 字节，超过 {limit} 字节上限")


class _HexReader(TextIOWrapper):
    """记录 IntelHex 停止解析的那一行，共用同一文件流检查剩余内容。"""
    last_record = ""

    def __next__(self):
        self.last_record = super().__next__()
        return self.last_record


@dataclass(frozen=True)
class LoadedProgram:
    name: str
    data: bytes
    display_name: str | None = None

    def __post_init__(self):
        if (not isinstance(self.name, str) or not self.name.lower().endswith(".bin")
                or _INVALID_NAME_CHARS.search(self.name) or PureWindowsPath(self.name).is_reserved()):
            raise ValueError("程序快照需要使用有效的 ASCII .bin 文件名")
        if not isinstance(self.data, bytes) or not self.data:
            raise ValueError("程序快照需要非空的二进制数据")

    @classmethod
    def from_file(cls, path, *, max_size=None):
        path = Path(path)
        if max_size is not None and (type(max_size) is not int or max_size < 1):
            raise ValueError("程序大小上限必须是正整数")
        limit = VOLUME_BYTES if max_size is None else min(max_size, VOLUME_BYTES)
        suffix = path.suffix.lower()
        if suffix == ".bin":
            with path.open("rb") as source:
                size = os.fstat(source.fileno()).st_size
                _check_size(size, limit)
                data = source.read(size + 1)
                if len(data) != size:
                    raise ValueError("读取时程序文件大小发生变化，请重新加载")
        elif suffix == ".hex":
            with _HexReader(path.open("rb"), encoding="ascii") as source:
                try:
                    hex_data = IntelHex(source)
                except IntelHexError as exc:
                    raise ValueError(f"HEX 文件无效（{exc}）") from exc
                if source.last_record.rstrip("\r\n").upper() != ":00000001FF":
                    raise ValueError("HEX 文件缺少有效的 EOF 结束记录")
                if any(line.strip() for line in source):
                    raise ValueError("HEX 的 EOF 结束记录后仍有内容")
            size = hex_data.maxaddr() - hex_data.minaddr() + 1 if len(hex_data) else 0
            _check_size(size, limit)
            data = hex_data.tobinstr()
        else:
            raise ValueError("请选择 .bin 或 .hex 程序文件")

        stem = _INVALID_NAME_CHARS.sub("", path.stem).strip(" _-") or "firmware"
        name = stem + ".bin"
        # 清洗非 ASCII 字符后也可能恰好得到 Windows 保留名。
        if PureWindowsPath(name).is_reserved():
            name = "firmware.bin"
        # The injected payload is always a BIN; keep the source stem for the LCD.
        return cls(name, data, display_name=path.stem + ".bin")

    def as_remote_image(self, slot, chip, desc, channel_b, quota_enabled, quota_count, opt,
                        note=None):
        algorithm_name = CHIP_ALGORITHMS.get(chip)
        if not algorithm_name:
            raise ValueError(f"芯片 {chip!r} 没有配套的本地算法")
        if getattr(sys, 'frozen', False):
            from writer_resources import read_resource
            algorithm = read_resource('algorithms/' + algorithm_name)
        else:
            algorithm = (_ALGORITHMS / algorithm_name).read_bytes()
        return RemoteImage(slot=slot, chip=chip, desc=desc,
                           program_name=unique_firmware_name(slot, base_hint=self.name),
                           algorithm_name=algorithm_name, channel_b=channel_b,
                           quota_enabled=quota_enabled, quota_remaining=quota_count if quota_enabled else 0,
                           program=self.data, algorithm=algorithm, opt=opt, note=note)
