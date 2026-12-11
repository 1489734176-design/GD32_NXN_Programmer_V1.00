"""Upload a sealed programmer firmware (DAPlink.bin) to the image service."""
from datetime import datetime
from pathlib import Path
import re

from desktop_qt import ScreenFitMixin
from PyQt5.QtCore import QThread, Qt
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (QDialog, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
                             QLineEdit, QPlainTextEdit, QPushButton, QVBoxLayout)

from firmware_package import APP_LIMIT, burn_code, check_app_binary, display_name
from image_reader import normalize_url
from remote_image_client import DEFAULT_KEY_PATH, DEFAULT_URL, RemoteImageClient


class FirmwareUploadWorker(QThread):
    def __init__(self, server_url, publisher_key, code, app, name):
        super().__init__()
        self.server_url, self.publisher_key, self.code = server_url, publisher_key, code
        self.app, self.name = app, name
        self.info, self.error = None, ""

    def run(self):
        try:
            client = RemoteImageClient(self.server_url, publisher_key=self.publisher_key)
            self.info = client.publish_firmware(self.app, self.name, self.code)
        except Exception as exc:
            message = str(exc) or type(exc).__name__
            # Same redaction as the image dialog: only labelled credential fields.
            for labels, secret in ((r"提取码|extraction[ _-]?code|\bcode", self.code),
                                   (r"发布凭据|发布密钥|publisher[ _-]?key|\bBearer", self.publisher_key)):
                if secret:
                    field = rf"""((?:{labels})["']?(?:\s*[:=：]\s*|\s+)["']?){re.escape(secret)}"""
                    message = re.sub(field, r"\g<1>•••", message, flags=re.IGNORECASE)
            self.error = message


class FirmwareUploadDialog(ScreenFitMixin, QDialog):
    def __init__(self, parent=None, open_file=None):
        super().__init__(parent)
        self.open_file = open_file or self._ask_file
        self.app = None
        self.app_name = ""
        self.worker = None
        self.setWindowTitle("上传升级文件")
        self.resize(820, 400)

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
        firmware_box = QGroupBox("烧录器升级固件")
        firmware = QFormLayout(firmware_box)
        self.btn_open = QPushButton("选择 DAPlink.bin…")
        self.btn_open.setToolTip("选择 Keil 生成的烧录器主程序 BIN（从 0x0800C000 运行）。")
        firmware.addRow(self.btn_open)
        self.lbl_name = QLabel("尚未选择")
        self.lbl_name.setTextFormat(Qt.PlainText)
        self.lbl_name.setWordWrap(True)
        firmware.addRow("文件", self.lbl_name)
        self.lbl_size = QLabel("--")
        firmware.addRow("大小", self.lbl_size)
        self.lbl_code = QLabel("--------")
        self.lbl_code.setFont(QFont("Consolas", 14, QFont.Bold))
        self.lbl_code.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_code.setToolTip("DAPlink.bin 全部字节累加的 SUM32。升级时烧录器屏幕和客户端显示同一个值。")
        firmware.addRow("烧录码", self.lbl_code)
        controls.addWidget(firmware_box)

        upload_box = QGroupBox("上传设置")
        upload = QFormLayout(upload_box)
        self.edit_server = QLineEdit(DEFAULT_URL)
        self.edit_server.setPlaceholderText("http://服务器局域网IP:8765")
        self.edit_server.setToolTip("局域网 IP 支持 HTTP 发布；发布凭据和提取码明文传输，仅用于可信内网。公网使用 HTTPS。")
        upload.addRow("服务器地址", self.edit_server)
        self.edit_key = QLineEdit()
        self.edit_key.setEchoMode(QLineEdit.Password)
        self.edit_key.setPlaceholderText("所选服务器的发布密钥")
        self.edit_key.setToolTip("默认本机服务可自动读取。")
        upload.addRow("发布凭据", self.edit_key)
        self.edit_code = QLineEdit()
        self.edit_code.setPlaceholderText("输入提取码")
        self.edit_code.setToolTip("客户凭此提取码升级。同一提取码重新上传会覆盖原固件。最多 128 个 UTF-8 字节。")
        upload.addRow("提取码", self.edit_code)
        self.btn_upload = QPushButton("上传")
        self.btn_upload.setToolTip("在本机加密后上传，服务器只保存密文。")
        upload.addRow(self.btn_upload)
        controls.addWidget(upload_box)
        controls.addStretch()
        self.btn_close = QPushButton("关闭")
        controls.addWidget(self.btn_close, alignment=Qt.AlignRight)

        for button in (self.btn_open, self.btn_upload, self.btn_close):
            button.setAutoDefault(False)
        self.btn_open.clicked.connect(self._choose)
        self.btn_upload.clicked.connect(self._start)
        self.btn_close.clicked.connect(self.reject)
        self.edit_code.textChanged.connect(self._update_controls)
        self.edit_key.textChanged.connect(self._update_controls)
        self.edit_server.textChanged.connect(self._load_publisher_key)
        self._load_publisher_key(self.edit_server.text())
        self._update_controls()

    def _ask_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择烧录器固件", "", "烧录器固件 (*.bin);;所有文件 (*)")
        return path

    def _load_publisher_key(self, address):
        key = ""
        if address.strip().rstrip("/") == DEFAULT_URL:
            try:
                key = DEFAULT_KEY_PATH.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                pass
        self.edit_key.setText(key)

    def _update_controls(self):
        idle = self.worker is None
        code = self.edit_code.text()
        ready = (idle and self.app is not None and bool(code.strip())
                 and len(code.encode("utf-8")) <= 128 and bool(self.edit_key.text().strip()))
        self.btn_upload.setEnabled(ready)
        for control in (self.btn_open, self.edit_server, self.edit_code, self.edit_key, self.btn_close):
            control.setEnabled(idle)

    def _append(self, message):
        timestamp = datetime.now().strftime("%H:%M:%S")
        for line in message.splitlines():
            self.log.appendPlainText(f"[{timestamp}] {line}")

    def _clear_firmware(self):
        self.app, self.app_name = None, ""
        self.lbl_name.setText("尚未选择")
        self.lbl_size.setText("--")
        self.lbl_code.setText("--------")

    def _choose(self):
        if self.worker is not None:
            return
        path = self.open_file()
        if not path:
            return
        try:
            with open(path, "rb") as stream:
                app = stream.read(APP_LIMIT + 1)
            name = display_name(Path(path).name)
            checksum = check_app_binary(app)
        except (OSError, ValueError) as exc:
            self._clear_firmware()
            self._append(f"无法使用 {Path(path).name}：{exc}")
            self._update_controls()
            return
        self.app, self.app_name = app, name
        self.lbl_name.setText(name)
        self.lbl_size.setText(f"{len(app)} 字节")
        self.lbl_code.setText(burn_code(checksum))
        self._append(f"已载入 {name}，{len(app)} 字节，烧录码 {burn_code(checksum)}")
        self._update_controls()

    def _start(self):
        if self.worker is not None or not self.btn_upload.isEnabled():
            return
        try:
            server_url = normalize_url(self.edit_server.text())
        except ValueError:
            self._append("请输入有效的 HTTP 或 HTTPS 服务器地址。")
            return
        self.worker = FirmwareUploadWorker(server_url, self.edit_key.text().strip(),
                                           self.edit_code.text(), self.app, self.app_name)
        self.worker.finished.connect(self._finished, Qt.QueuedConnection)
        self._append(f"正在加密并上传 {self.app_name}…")
        self._update_controls()
        self.worker.start()

    def _finished(self):
        worker = self.worker
        self.worker = None
        if worker.error:
            self._append(f"上传失败：{worker.error}")
        else:
            info = worker.info
            published = datetime.fromisoformat(info["published_at"]).astimezone()
            self._append(f"上传成功：{info['name']}，烧录码 {burn_code(info['checksum'])}，"
                         f"{info['size']} 字节，上传时间 {published:%Y-%m-%d %H:%M:%S}")
            self._append("客户在客户端点「固件升级」并输入此提取码即可升级。")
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
