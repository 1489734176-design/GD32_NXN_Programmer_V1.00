#!/usr/bin/env python3
"""
Chip OPT configuration reader.
Loads chip model and OPT byte definitions from chip_config.json.
"""

import json
import os
import sys


# 镜像记录保留独立型号键；不同封装可共用硬件配置与算法。
_CHIP_HARDWARE_MODELS = {'NX32F003TS': 'MM32SPIN0230'}
_CHIP_PIN_COUNTS = {'MM32SPIN0230': 28, 'NX32F003TS': 24}

CHIP_DISPLAY_NAMES = {
    'MM32G0001A': 'NX32F001T',
    'MM32SPIN0230': 'NX32F002TS',
    'NX32F003TS': 'NX32F003TS',
}

CHIP_ALGORITHMS = {
    'MM32G0001A': 'MM32G001-OPT_ext.bin',
    'MM32SPIN0230': 'MM32SPIN0230-OPT_ext.bin',
}
# 仅有算法名的旧镜像仍优先识别为原型号（NX32F002TS）。
CHIP_ALGORITHMS.update({variant: CHIP_ALGORITHMS[hardware]
                        for variant, hardware in _CHIP_HARDWARE_MODELS.items()})


def _opt_layout(chip):
    words = chip['opt_words']
    addresses = [int(word['address'], 16) for word in words]
    base = min(addresses)
    return [(address - base, word) for address, word in zip(addresses, words)], max(addresses) - base + 2


def opt_bin_size(chip):
    """Length of the configured words, excluding the algorithm's trailing padding."""
    return _opt_layout(chip)[1]


def encode_opt_bin(chip, values):
    """Encode editable fields into the same low byte + complement format used for injection."""
    layout, length = _opt_layout(chip)
    data = bytearray(b'\xFF' * length)
    for offset, word in layout:
        low = 0xFF
        for field in word['fields']:
            if field.get('byte'):
                low = values.get(field['name'], field.get('default', 0xFF))
                break
            if 'bit' in field:
                bit = field['bit']
                value = values.get(field['name'], field.get('default', 1))
                low = (low & ~(1 << bit)) | (int(bool(value)) << bit)
        data[offset:offset + 2] = bytes((low, low ^ 0xFF))
    return bytes(data)


def decode_opt_bin(chip, data):
    """Return field values only if the file can be represented without changing any bytes."""
    layout, length = _opt_layout(chip)
    if len(data) != length:
        raise ValueError(f"当前芯片的 OPT BIN 应为 {length} 字节。请选择 OPT 文件，而不是主程序。")
    values = {}
    for offset, word in layout:
        low, high = data[offset:offset + 2]
        if low ^ high != 0xFF:
            raise ValueError(f"{word['name']} 的高字节不是低字节的反码。")
        for field in word['fields']:
            if field.get('byte'):
                value = low
            elif 'bit' in field:
                value = (low >> field['bit']) & 1
            else:
                continue
            if value not in {option['value'] for option in field['options']}:
                raise ValueError(f"当前芯片不支持 {field['name']} = 0x{value:02X}。")
            values[field['name']] = value
    if encode_opt_bin(chip, values) != data:
        raise ValueError("OPT BIN 含有当前芯片配置未定义的位或字节，不能原样导入。")
    return values


class OptConfig:
    """读取芯片OPT配置与固定配套算法。"""

    def __init__(self, json_path=None, bindings_path=None):
        if getattr(sys, 'frozen', False):
            from writer_resources import read_resource
            self.data = json.loads(read_resource('chip_config.json'))
        else:
            if json_path is None:
                json_path = os.path.join(os.path.dirname(__file__), 'chip_config.json')
            with open(json_path, 'r', encoding='utf-8') as f:
                self.data = json.load(f)
        for variant, hardware in _CHIP_HARDWARE_MODELS.items():
            if hardware in self.data:
                self.data[variant] = self.data[hardware]
        # 保留bindings_path参数兼容旧调用；不再读取或保存可编辑的算法绑定。

    def get_chip_models(self):
        """Return sorted list of available chip model names."""
        return sorted(self.data.keys())

    def get_chip(self, model):
        """Return OPT configuration dict for a given chip model, or None."""
        return self.data.get(model)

    def get_pin_count(self, model):
        """Return the known package pin count, or None."""
        return _CHIP_PIN_COUNTS.get(model)

    def get_algorithm(self, model):
        # 未选择或未知芯片返回空名，不能套用其他芯片算法。
        return CHIP_ALGORITHMS.get(model, '')
