"""Wire format for sealed assets. This module handles only ciphertext and public metadata."""
from dataclasses import dataclass
from hashlib import sha256
import re
import struct

from image_tool import sum32


SEALED_HEADER = struct.Struct("<4s16sBBI")
SEALED_SUITE = "NXS4"
SEALED_MAGIC = SEALED_SUITE.encode("ascii")
SEALED_BLOCK_BYTES = 512
SEALED_TAG_BYTES = 16
SEALED_OPT_PRESENT = 0x80
ASSET_ROLES = {"program": 1, "algorithm": 2, "opt": 3}


def revision_bytes(revision):
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{32}", revision):
        raise ValueError("发布版本无效，请重新查询镜像")
    return bytes.fromhex(revision)


def sealed_size(size):
    if not size:
        return 0
    blocks = (size + SEALED_BLOCK_BYTES - 1) // SEALED_BLOCK_BYTES
    return SEALED_HEADER.size + size + blocks * SEALED_TAG_BYTES


@dataclass(frozen=True)
class SealedImage:
    assets: dict[str, bytes]

    @classmethod
    def decode(cls, package, info):
        """Check the length, digest and identity of each opaque asset against its receipt."""
        if info.get("sealed_suite") != SEALED_SUITE:
            raise ValueError("密封镜像版本不受支持，请由发布者重新发布")
        revision = revision_bytes(info["revision"])
        policy = SEALED_OPT_PRESENT if info["opt_size"] else 0
        assets = {}
        offset = 0
        for name, role in ASSET_ROLES.items():
            size = info[name + "_size"]
            if not size:
                continue
            end = offset + sealed_size(size)
            asset = package[offset:end]
            expected = (SEALED_MAGIC, revision, info["slot"], role | policy, size)
            if (end > len(package) or SEALED_HEADER.unpack_from(asset) != expected
                    or sha256(asset).hexdigest() != info[name + "_sha256"]):
                raise ValueError(f"密封镜像 {name} 校验失败")
            assets[name] = asset
            offset = end
        if offset != len(package):
            raise ValueError("密封镜像包长度不一致")
        if sum32(assets["program"]) != info["checksum"]:
            raise ValueError("密封主程序 SUM32 校验失败")
        return cls(assets)
