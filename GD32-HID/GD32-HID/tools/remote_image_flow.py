"""Operations exposed by the remote image dialog. A claim is never replayed."""
from remote_image_device import CommittedImageError, export_image, install_image, preflight


def publish_image(client, device, slot, code, limit):
    image = export_image(device, slot)
    return client.publish(image, code, limit)


def pull_image(client, device, slot, code):
    info = client.query(slot, code)
    if info['remaining'] == 0:
        raise RuntimeError(f'镜像 {slot:03d} 的提取次数已用尽')
    preflight(device, slot, info)
    image, receipt = client.claim(slot, code, info['revision'])
    charge = f"服务器已扣 1 次，已用 {receipt['used']} 次，剩余 {receipt['remaining']} 次。"
    try:
        warning = install_image(device, slot, image)
    except CommittedImageError as exc:
        raise RuntimeError(f"{charge}镜像 {slot:03d} 已写入，请在烧录器上核对当前选择。{exc}") from exc
    except Exception as exc:
        raise RuntimeError(f"{charge}烧录器未确认镜像 {slot:03d} 写入成功：{exc}") from exc
    return dict(receipt, warning=warning) if warning else receipt
