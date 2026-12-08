"""Operations exposed by the remote image dialog. A claim is never replayed."""
from remote_image_device import CommittedImageError, install_image, preflight
from sealed_image import SEALED_SUITE


class ChargedPullError(RuntimeError):
    def __init__(self, receipt, detail):
        self.receipt = receipt
        self.detail = detail
        super().__init__(receipt + detail)


def pull_image(client, device, slot, code):
    info = client.query(slot, code)
    if info.get('sealed_suite') != SEALED_SUITE:
        raise RuntimeError('此镜像需要由发布方重新发布')
    if info['remaining'] == 0:
        raise RuntimeError(f'镜像 {slot:03d} 的提取次数已用尽')
    preflight(device, slot, info)
    image, receipt = client.claim(slot, code, info['revision'])
    charge = f"服务器已扣 1 次，已用 {receipt['used']} 次，剩余 {receipt['remaining']} 次。"
    try:
        installed = install_image(device, slot, image, sealed_info=receipt)
    except CommittedImageError as exc:
        raise ChargedPullError(charge, f"镜像 {slot:03d} 已写入，请在烧录器上核对当前选择。{exc}") from exc
    except Exception as exc:
        raise ChargedPullError(charge, f"烧录器未确认镜像 {slot:03d} 写入成功：{exc}") from exc
    result = dict(receipt, device_display_name=installed.display_name)
    if installed.warning:
        result['warning'] = installed.warning
    return result
