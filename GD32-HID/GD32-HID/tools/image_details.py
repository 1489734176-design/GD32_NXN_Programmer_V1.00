from datetime import datetime
from image_tool import display_program_name
from opt_config import CHIP_ALGORITHMS, CHIP_DISPLAY_NAMES
from sealed_image import SEALED_SUITE


def _summary_lines(info, device_display_name=None):
    burn = f"{info['quota_remaining']} 次" if info["quota_enabled"] else "不限次数"
    chip = info["chip"]
    if not chip:  # Legacy migrated slots sometimes identify the chip only by its algorithm.
        chip = next((model for model, name in CHIP_ALGORITHMS.items()
                     if name.casefold() == info["algorithm_name"].casefold()), "")
    display_chip = CHIP_DISPLAY_NAMES.get(chip.upper(), chip) or "（未记录）"
    channel = {True: "A + B", False: "A", None: "沿用设备设置"}[info["channel_b"]]
    published = datetime.fromisoformat(info["published_at"]).astimezone()
    program = display_program_name(info["slot"], info["program_name"])
    current_suite = info.get("sealed_suite") == SEALED_SUITE
    checksum = f"    密文 SUM32  {info['checksum']:08X}" if current_suite else ""
    program_lines = (f"主程序  {program}{checksum}",)
    if device_display_name is not None and device_display_name != program:
        program_lines += (f"烧录器显示  {device_display_name}",)
    if not current_suite:
        program_lines += ("此镜像需由发布方重新推送后才能领取",)
    return (
        f"镜像 {info['slot']:03d}    烧录说明  {info['desc'] or '（未填写）'}",
        f"芯片  {display_chip}    烧录通道  {channel}",
        *program_lines,
        f"程序烧录次数限制  {burn}",
        f"发布时间  {published:%Y-%m-%d %H:%M:%S %z}",
        f"提取次数  允许 {info['limit']} 次，已提取 {info['used']} 次，剩余 {info['remaining']} 次",
    )
