"""Customer-only NX Writer: query or install one numbered mirror image."""
import re
import sys
from datetime import datetime
from pathlib import Path

from desktop_qt import _fix_qt_plugin_path
_fix_qt_plugin_path()

from PyQt5.QtCore import Qt, QThread
from PyQt5.QtGui import QIcon, QIntValidator, QPixmap
from PyQt5.QtWidgets import (QApplication, QComboBox, QFormLayout, QHBoxLayout, QLabel,
                             QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QPushButton,
                             QSplitter, QStyle, QVBoxLayout, QWidget)

from image_details import _summary_lines
from image_reader import DEFAULT_URL, ImageReader, normalize_url
from probe_device import DAPLinkDevice
from remote_image_flow import ChargedPullError, pull_image


class CustomerJob(QThread):
    def __init__(self, action, url, slot, code, device_factory):
        super().__init__()
        self.action, self.url, self.slot, self.code = action, url, slot, code
        self.device_factory = device_factory
        self.info, self.error = None, ''

    def run(self):
        device = None
        try:
            reader = ImageReader(self.url)
            if self.action == '查询':
                self.info = reader.query(self.slot, self.code)
            else:
                device = self.device_factory()
                self.info = pull_image(reader, device, self.slot, self.code)
        except Exception as exc:
            # A remote service may return untrusted text, including the submitted code.
            receipt = exc.receipt if isinstance(exc, ChargedPullError) else ''
            message = exc.detail if isinstance(exc, ChargedPullError) else (str(exc) or type(exc).__name__)
            self.error = receipt + ' '.join(message.replace(self.code, '•••').splitlines())[:1200]
        finally:
            self.code = ''
            if device is not None and hasattr(device, 'disconnect'):
                try:
                    device.disconnect()
                except Exception:
                    pass  # A stale USB handle must not overwrite the confirmed server/device result.


class CustomerWriter(QMainWindow):
    def __init__(self, device_factory=DAPLinkDevice):
        super().__init__()
        self.device_factory, self.worker = device_factory, None
        self.setWindowTitle('NX Writer · 客户镜像工具')
        self.resize(690, 625)
        brand = QPixmap(str(Path(__file__).with_name('nxn_brand.png')))
        if not brand.isNull():
            self.setWindowIcon(QIcon(brand.copy(0, 0, brand.height(), brand.height())))
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(18, 16, 18, 12)
        layout.setSpacing(9)
        self.setCentralWidget(root)
        form = QFormLayout()
        self.address = QLineEdit(DEFAULT_URL)
        self.address.setPlaceholderText('http://192.168.1.20:8765')
        form.addRow('服务器地址', self.address)
        fields = QHBoxLayout()
        self.slot = QComboBox()
        self.slot.setEditable(True)
        self.slot.setInsertPolicy(QComboBox.NoInsert)
        self.slot.addItems([f'{slot:03d}' for slot in range(100)])
        self.slot.setValidator(QIntValidator(0, 99, self.slot))
        self.slot.setMaxVisibleItems(12)
        fields.addWidget(self.slot, 1)
        fields.addWidget(QLabel('提取码'))
        self.code = QLineEdit()
        self.code.setEchoMode(QLineEdit.Password)
        self.code.setPlaceholderText('输入提取码')
        self.code.setMaxLength(128)
        fields.addWidget(self.code, 3)
        form.addRow('镜像号', fields)
        layout.addLayout(form)
        actions = QHBoxLayout()
        actions.addStretch()
        self.query = QPushButton('查询')
        self.pull = QPushButton('拉取到烧录器')
        self.query.setIcon(self.style().standardIcon(QStyle.SP_FileDialogContentsView))
        self.pull.setIcon(self.style().standardIcon(QStyle.SP_ArrowDown))
        actions.addWidget(self.query)
        actions.addWidget(self.pull)
        layout.addLayout(actions)
        split = QSplitter(Qt.Vertical)
        self.details = QPlainTextEdit(readOnly=True)
        self.details.setPlaceholderText('尚未查询')
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(1000)
        for title, field in [('镜像信息', self.details), ('本次操作日志', self.log)]:
            pane = QWidget()
            items = QVBoxLayout(pane)
            items.setContentsMargins(0, 0, 0, 0)
            items.addWidget(QLabel(title))
            items.addWidget(field)
            split.addWidget(pane)
        split.setSizes([220, 170])
        layout.addWidget(split, 1)
        self.query.clicked.connect(lambda: self._start('查询'))
        self.pull.clicked.connect(lambda: self._start('拉取'))
        self.code.returnPressed.connect(self.query.click)
        for signal in (self.address.textChanged, self.slot.currentTextChanged, self.code.textChanged):
            signal.connect(self._changed)
        self._changed()
        self.code.setFocus()

    def _changed(self):
        self.details.clear()
        self._controls()

    def _controls(self):
        idle = self.worker is None
        try:
            normalize_url(self.address.text())
            slot = self.slot.currentText()
            valid = (bool(re.fullmatch(r'[0-9]{1,3}', slot)) and int(slot) < 100 and
                     bool(self.code.text().strip()) and len(self.code.text().encode('utf-8')) <= 128)
        except ValueError:
            valid = False
        for w in (self.address, self.slot, self.code):
            w.setEnabled(idle)
        for w in (self.query, self.pull):
            w.setEnabled(idle and valid)

    def _record(self, text):
        now = datetime.now().astimezone()
        line = f'[{now:%Y-%m-%d %H:%M:%S %z}] {text}'
        self.log.appendPlainText(line)

    def _start(self, action):
        if self.worker or not self.query.isEnabled():
            return
        slot = int(self.slot.currentText())
        url = normalize_url(self.address.text())
        if action == '拉取' and QMessageBox.question(self, '确认拉取',
                f'将覆盖烧录器镜像 {slot:03d} 并切换到该镜像。\n服务器领取成功即扣 1 次，随后写入失败也会计次。继续吗？',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            self._record(f'镜像 {slot:03d}　拉取已取消')
            return
        self.details.clear()
        self._record(f'镜像 {slot:03d}　开始{action}')
        self.worker = CustomerJob(action, url, slot, self.code.text(), self.device_factory)
        self.worker.finished.connect(self._finished, Qt.QueuedConnection)
        self._controls()
        self.statusBar().showMessage(f'正在{action}镜像 {slot:03d}…')
        self.worker.start()

    def _finished(self):
        job = self.worker
        self.worker = None
        result = f'镜像 {job.slot:03d}　{job.action}'
        if job.info is None:
            result += '失败：' + job.error
        else:
            info = job.info
            result += f"成功，已提取 {info['used']} 次，剩余 {info['remaining']} 次"
            try:
                lines = _summary_lines(info, info.get('device_display_name'))
            except (ValueError, OverflowError, OSError):
                lines = (result, '部分镜像信息无法显示')
            warning = info.get('warning')
            if warning:
                warning = str(warning).replace(self.code.text(), '•••')
                lines += (warning,)
                result += '；' + warning
            self.details.setPlainText('\n'.join(lines))
        self.statusBar().showMessage(result)
        self._record(result)
        job.deleteLater()
        self._controls()

    def closeEvent(self, event):
        if self.worker:
            self.statusBar().showMessage('请等待当前操作完成后关闭窗口')
            event.ignore()
        else:
            super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    app.setStyle('Fusion')
    window = CustomerWriter()
    window.show()
    return app.exec_()


if __name__ == '__main__':
    sys.exit(main())
