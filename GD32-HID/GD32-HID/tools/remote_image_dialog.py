"""对主界面选定的镜像号执行本机服务发布、查询和领取。"""
from datetime import datetime
import re

from PyQt5.QtCore import QThread, Qt
from PyQt5.QtWidgets import (
    QComboBox, QDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QSpinBox, QVBoxLayout,
)

from image_tool import display_program_name
from opt_config import CHIP_ALGORITHMS, CHIP_DISPLAY_NAMES
from remote_image import RemoteImage
from remote_image_client import DEFAULT_KEY_PATH, DEFAULT_URL, RemoteImageClient
from remote_image_device import export_image
from remote_image_flow import pull_image


ACTION_NAMES = {"publish": "推送", "query": "查询", "pull": "拉取"}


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
    program_lines = (f"主程序  {program}    SUM32  {info['checksum']:08X}",)
    if device_display_name is not None and device_display_name != program:
        program_lines += (f"烧录器显示  {device_display_name}",)
    return (
        f"镜像 {info['slot']:03d}    烧录说明  {info['desc'] or '（未填写）'}",
        f"芯片  {display_chip}    烧录通道  {channel}",
        *program_lines,
        f"程序烧录次数限制  {burn}",
        f"发布时间  {published:%Y-%m-%d %H:%M:%S %z}",
        f"提取次数  允许 {info['limit']} 次，已提取 {info['used']} 次，剩余 {info['remaining']} 次",
    )


class RemoteImageWorker(QThread):
    def __init__(self, action, slot, code, limit, publisher_key, image=None, device=None,
                 device_publish_quota=None):
        super().__init__()
        self.action = action
        self.device = device
        self.image = image
        self.device_publish_quota = device_publish_quota
        self.slot = slot
        self.code = code
        self.limit = limit
        self.publisher_key = publisher_key
        self.info = None
        self.lines = ()
        self.error = ""

    def run(self):
        try:
            client = RemoteImageClient(DEFAULT_URL, publisher_key=self.publisher_key)
            if self.action == "query":
                info = client.query(self.slot, self.code)
            elif self.action == "publish":
                image = self.image
                if self.device_publish_quota is not None:
                    image = export_image(self.device, self.slot, quota_setting=self.device_publish_quota)
                info = client.publish(image, self.code, self.limit)
            else:
                info = pull_image(client, self.device, self.slot, self.code)
            self.lines = _summary_lines(info, info.get("device_display_name") if self.action == "pull" else None)
            if info.get("warning"):
                self.lines += (info["warning"],)
            self.info = info
        except Exception as exc:
            message = str(exc) or type(exc).__name__
            # Only redact credential fields. A numeric code can also be a real
            # slot number, an offset or the actual charge/remaining count.
            for labels, secret in ((r"提取码|extraction[ _-]?code|\bcode", self.code),
                                   (r"发布凭据|发布密钥|publisher[ _-]?key|\bBearer", self.publisher_key)):
                if secret:
                    field = rf"""((?:{labels})["']?(?:\s*[:=：]\s*|\s+)["']?){re.escape(secret)}"""
                    message = re.sub(field, r"\g<1>•••", message, flags=re.IGNORECASE)
            self.error = message


class RemoteImageDialog(QDialog):
    def __init__(self, slot, device, parent=None, build_image=None, device_publish_quota=None):
        super().__init__(parent)
        self.slot = slot
        self.device = device
        self.build_image = build_image
        self.device_publish_quota = device_publish_quota
        self.usb_available = True
        self.worker = None
        self.last_pull = None
        self.setWindowTitle(f"镜像推取 · {slot:03d}")
        self.resize(840, 430)

        root = QHBoxLayout(self)
        log_box = QGroupBox("操作日志")
        log_layout = QVBoxLayout(log_box)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1000)
        log_layout.addWidget(self.log)
        root.addWidget(log_box, 3)

        controls = QVBoxLayout()
        root.addLayout(controls, 2)
        access_box = QGroupBox(f"镜像 {slot:03d}")
        access = QFormLayout(access_box)
        access.addRow("本机服务", QLabel(DEFAULT_URL))
        self.edit_code = QLineEdit()
        self.edit_code.setPlaceholderText("输入提取码")
        self.edit_code.setToolTip("最多 128 个 UTF-8 字节，保留前导零。")
        access.addRow("提取码", self.edit_code)
        self.btn_query = QPushButton("查询")
        self.btn_query.setToolTip("查看服务器发布信息和剩余次数，查询不扣除提取次数。")
        self.btn_pull = QPushButton("拉取到烧录器")
        access_buttons = QHBoxLayout()
        access_buttons.addWidget(self.btn_query)
        access_buttons.addWidget(self.btn_pull)
        access.addRow(access_buttons)
        controls.addWidget(access_box)

        publish_box = QGroupBox("发布设置")
        publish = QFormLayout(publish_box)
        self.cmb_source = QComboBox()
        if build_image is not None:
            self.cmb_source.addItem("已载入的程序", "local")
        if device_publish_quota is not None:
            self.cmb_source.addItem(f"烧录器镜像 {slot:03d}", "device")
        if self.cmb_source.count():
            publish.addRow("推送来源", self.cmb_source)
        self.spin_limit = QSpinBox()
        self.spin_limit.setRange(1, 2_147_483_647)
        self.spin_limit.setSuffix(" 次")
        self.spin_limit.setToolTip("每次领取扣 1 次提取额度。程序烧录次数限制取自主界面设置。")
        publish.addRow("允许提取次数", self.spin_limit)
        self.edit_key = QLineEdit()
        self.edit_key.setEchoMode(QLineEdit.Password)
        self.edit_key.setPlaceholderText("仅推送时需要")
        self.edit_key.setToolTip("本机服务首次启动时生成 tools/.remote_image_service/publisher.key。")
        try:
            self.edit_key.setText(DEFAULT_KEY_PATH.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeError):
            pass  # 未自动加载时仍可手动粘贴发布凭据。
        publish.addRow("发布凭据", self.edit_key)
        self.btn_publish = QPushButton("推送到服务器")
        self.btn_publish.setToolTip("将所选来源发布到此镜像号，烧录次数限制取自主界面设置。")
        if not self.cmb_source.count():
            hint = "请在主界面加载程序并选择芯片，或连接已保存此镜像的烧录器。"
            self.btn_publish.setToolTip(hint)
            label = QLabel(hint)
            label.setWordWrap(True)
            publish.addRow(label)
        publish.addRow(self.btn_publish)
        controls.addWidget(publish_box)
        controls.addStretch()
        self.btn_close = QPushButton("关闭")
        controls.addWidget(self.btn_close, alignment=Qt.AlignRight)

        for button in (self.btn_query, self.btn_pull, self.btn_publish, self.btn_close):
            button.setAutoDefault(False)
        self.btn_query.clicked.connect(lambda: self._start("query"))
        self.btn_pull.clicked.connect(lambda: self._start("pull"))
        self.btn_publish.clicked.connect(lambda: self._start("publish"))
        self.btn_close.clicked.connect(self.reject)
        self.edit_code.textChanged.connect(self._update_controls)
        self.edit_key.textChanged.connect(self._update_controls)
        self.cmb_source.currentIndexChanged.connect(self._update_controls)
        self.edit_code.setFocus()
        self._update_controls()

    def _update_controls(self):
        idle = self.worker is None
        code = self.edit_code.text()
        ready = idle and bool(code.strip()) and len(code.encode("utf-8")) <= 128
        self.btn_query.setEnabled(ready)
        self.btn_pull.setEnabled(ready and self.usb_available)
        source = self.cmb_source.currentData()
        source_ready = source == "local" or (source == "device" and self.usb_available)
        self.btn_publish.setEnabled(ready and source_ready and bool(self.edit_key.text().strip()))
        self.cmb_source.setEnabled(idle and self.cmb_source.count() > 1)
        for control in (self.edit_code, self.edit_key, self.spin_limit, self.btn_close):
            control.setEnabled(idle)

    def set_pull_available(self, available):
        self.usb_available = bool(available)
        self._update_controls()

    def _append(self, message):
        timestamp = datetime.now().strftime("%H:%M:%S")
        for line in message.splitlines():
            self.log.appendPlainText(f"[{timestamp}] {line}")

    def _start(self, action):
        button = {"query": self.btn_query, "pull": self.btn_pull, "publish": self.btn_publish}[action]
        if self.worker is not None or not button.isEnabled():
            return
        image = None
        source = self.cmb_source.currentData() if action == "publish" else None
        if source == "local":
            try:
                image = self.build_image()
                if not isinstance(image, RemoteImage) or image.slot != self.slot:
                    raise ValueError("本地镜像与当前选择的镜像号不一致")
            except Exception as exc:
                self._append(f"推送失败：{exc}")
                return
        if action == "pull":
            answer = QMessageBox.question(
                self, "确认拉取镜像", f"将覆盖烧录器内的镜像 {self.slot:03d} 并切换到该槽。\n"
                "服务器成功领取时扣除 1 次提取额度，后续设备写入失败也会计次。继续吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
        key = self.edit_key.text().strip() if action == "publish" else ""
        device = self.device if action == "pull" or source == "device" else None
        quota = self.device_publish_quota if source == "device" else None
        self.worker = RemoteImageWorker(action, self.slot, self.edit_code.text(), self.spin_limit.value(),
                                        key, image=image, device=device, device_publish_quota=quota)
        self.worker.finished.connect(self._finished, Qt.QueuedConnection)
        self._append(f"正在{ACTION_NAMES[action]}镜像 {self.slot:03d}…")
        self._update_controls()
        self.worker.start()

    def _finished(self):
        worker = self.worker
        name = ACTION_NAMES[worker.action]
        if worker.action == "pull":
            self.last_pull = worker.info or {}
        if worker.error:
            self._append(f"{name}失败：{worker.error}")
        else:
            self._append(f"{name}成功")
            for line in worker.lines:
                self._append(line)
        self.worker = None
        worker.deleteLater()
        self._update_controls()

    def reject(self):
        if self.worker is None:
            super().reject()

    def closeEvent(self, event):
        if self.worker is not None:
            event.ignore()
        else:
            super().closeEvent(event)
