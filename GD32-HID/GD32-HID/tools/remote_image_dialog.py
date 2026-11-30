"""对主界面选定的镜像号执行本机服务发布、查询和领取。"""
from datetime import datetime
import re

from PyQt5.QtCore import QThread, Qt
from PyQt5.QtWidgets import (
    QDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QSpinBox, QVBoxLayout,
)

from remote_image_client import DEFAULT_KEY_PATH, DEFAULT_URL, RemoteImageClient
from remote_image_flow import publish_image, pull_image


ACTION_NAMES = {"publish": "推送", "query": "查询", "pull": "拉取"}


def _summary_lines(info):
    burn = f"剩余 {info['quota_remaining']} 次" if info["quota_enabled"] else "不限次数"
    channel = {True: "A + B", False: "A", None: "沿用设备设置"}[info["channel_b"]]
    published = datetime.fromisoformat(info["published_at"]).astimezone()
    return (
        f"镜像 {info['slot']:03d}    烧录说明  {info['desc'] or '（未填写）'}",
        f"芯片  {info['chip'] or '（未记录）'}    烧录通道  {channel}",
        f"主程序  {info['program_name']}    SUM32  {info['checksum']:08X}",
        f"算法  {info['algorithm_name']}    OPT  {info['opt_size']} 字节",
        f"设备烧录次数  {burn}",
        f"发布时间  {published:%Y-%m-%d %H:%M:%S %z}",
        f"提取次数  允许 {info['limit']} 次，已提取 {info['used']} 次，剩余 {info['remaining']} 次",
    )


class RemoteImageWorker(QThread):
    def __init__(self, action, device, slot, code, limit, publisher_key):
        super().__init__()
        self.action = action
        self.device = device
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
                info = publish_image(client, self.device, self.slot, self.code, self.limit)
            else:
                info = pull_image(client, self.device, self.slot, self.code)
            self.lines = _summary_lines(info)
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
    def __init__(self, slot, device, parent=None):
        super().__init__(parent)
        self.slot = slot
        self.device = device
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
        self.spin_limit = QSpinBox()
        self.spin_limit.setRange(1, 2_147_483_647)
        self.spin_limit.setSuffix(" 次")
        self.spin_limit.setToolTip("服务器每领取一次扣 1 次。设备烧录次数随镜像保存。")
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
        self.btn_publish.setToolTip("用烧录器内的此槽替换服务器同号镜像，重新设置提取码和允许提取次数。")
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
        self.edit_code.setFocus()
        self._update_controls()

    def _update_controls(self):
        idle = self.worker is None
        code = self.edit_code.text()
        ready = idle and bool(code.strip()) and len(code.encode("utf-8")) <= 128
        self.btn_query.setEnabled(ready)
        self.btn_pull.setEnabled(ready)
        self.btn_publish.setEnabled(ready and bool(self.edit_key.text().strip()))
        for control in (self.edit_code, self.edit_key, self.spin_limit, self.btn_close):
            control.setEnabled(idle)

    def _append(self, message):
        timestamp = datetime.now().strftime("%H:%M:%S")
        for line in message.splitlines():
            self.log.appendPlainText(f"[{timestamp}] {line}")

    def _start(self, action):
        if self.worker is not None:
            return
        if action == "pull":
            answer = QMessageBox.question(
                self, "确认拉取镜像", f"将覆盖烧录器内的镜像 {self.slot:03d} 并切换到该槽。\n"
                "服务器成功领取时扣除 1 次提取额度，后续设备写入失败也会计次。继续吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
        key = self.edit_key.text().strip() if action == "publish" else ""
        self.worker = RemoteImageWorker(action, self.device, self.slot, self.edit_code.text(),
                                        self.spin_limit.value(), key)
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
