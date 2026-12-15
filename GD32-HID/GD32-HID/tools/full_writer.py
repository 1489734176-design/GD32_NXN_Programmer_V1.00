"""Full NX Writer with publisher maintenance and opt-in local mirror hosting."""
import ipaddress
import sqlite3
import sys

from daplink_manager import DAPLinkManager  # Sets the Qt plugin paths before importing Qt.
from desktop_qt import ScreenFitMixin, configure_high_dpi
from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtNetwork import QAbstractSocket, QNetworkInterface
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel,
    QPushButton, QVBoxLayout, QMessageBox,
)

import publisher_wipe
import remote_image_client
from remote_image_server import LOOPBACK, SERVICE_PORT, ImageStore, load_or_create_key
from remote_image_server import MirrorServer as _MirrorServer


def _lan_ipv4_addresses():
    addresses = set()
    for interface in QNetworkInterface.allInterfaces():
        flags = interface.flags()
        required = QNetworkInterface.IsUp | QNetworkInterface.IsRunning
        if flags & required != required or flags & QNetworkInterface.IsLoopBack:
            continue
        for entry in interface.addressEntries():
            addr = entry.ip()
            if addr.protocol() == QAbstractSocket.IPv4Protocol:
                ip = ipaddress.IPv4Address(addr.toString())
                if not (ip.is_loopback or ip.is_unspecified or ip.is_multicast):
                    addresses.add(ip)
    return [str(ip) for ip in sorted(addresses)]


class _ServiceThread(QThread):
    listening = pyqtSignal(int)

    def __init__(self, lan, parent):
        super().__init__(parent)
        self.host = '0.0.0.0' if lan else LOOPBACK
        self.port = SERVICE_PORT
        self.key_path = remote_image_client.DEFAULT_KEY_PATH
        self.error = ''

    def run(self):
        try:
            with _MirrorServer((self.host, self.port)) as server:
                try:
                    server.server_bind()
                except OSError:
                    self.error = (f'无法监听端口 {self.port}。若镜像服务已在运行，'
                                  '可直接使用主窗口的“镜像推取”。')
                    return
                if self.isInterruptionRequested():
                    return
                key = load_or_create_key(self.key_path)
                server.publisher_auth = ('Bearer ' + key).encode('ascii')
                server.store = ImageStore(self.key_path.parent / 'images.sqlite3')
                server.server_activate()
                self.listening.emit(server.server_port)
                while not self.isInterruptionRequested():
                    server.handle_request()
        except (OSError, sqlite3.Error, ValueError):
            self.error = '启动失败，请检查本机发布密钥、镜像数据库及目录权限。'


class _ServiceDialog(ScreenFitMixin, QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle('镜像服务')
        self.resize(450, 160)
        self.worker = None
        layout = QVBoxLayout(self)
        self.status = QLabel('本窗口未启动服务。')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.lan = QCheckBox('允许局域网访问（仅限可信网络）')
        self.lan.setToolTip('勾选后允许局域网查询、领取和凭发布密钥上传；HTTP 明文传输凭据，仅限可信内网。')
        layout.addWidget(self.lan)
        row = QHBoxLayout()
        layout.addLayout(row)
        row.addWidget(QLabel('服务地址'))
        self.addresses = QComboBox()
        row.addWidget(self.addresses, 1)
        self.copy_button = QPushButton('复制地址')
        self.copy_button.clicked.connect(self._copy_address)
        row.addWidget(self.copy_button)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        buttons.addStretch()
        self.start_button = QPushButton('启动服务')
        self.start_button.clicked.connect(self._start)
        buttons.addWidget(self.start_button)
        self.stop_button = QPushButton('停止服务')
        self.stop_button.clicked.connect(self._stop)
        buttons.addWidget(self.stop_button)
        self._update_controls()

    def _update_controls(self):
        idle = self.worker is None
        self.start_button.setEnabled(idle)
        self.lan.setEnabled(idle)
        self.stop_button.setEnabled(not idle and not self.worker.isInterruptionRequested())
        self.addresses.setEnabled(self.addresses.count() > 0)
        self.copy_button.setEnabled(self.addresses.isEnabled())

    def _copy_address(self):
        QApplication.clipboard().setText(self.addresses.currentText())

    def _start(self):
        if self.worker is not None:
            return
        self.worker = _ServiceThread(self.lan.isChecked(), self)
        self.worker.listening.connect(self._listening)
        self.worker.finished.connect(self._finished)
        self.status.setText('正在启动…')
        self._update_controls()
        self.worker.start()

    def _listening(self, port):
        if self.worker.isInterruptionRequested():
            return
        self.addresses.addItem(f'http://127.0.0.1:{port}')
        if self.lan.isChecked():
            ips = _lan_ipv4_addresses()
            self.addresses.addItems([f'http://{ip}:{port}' for ip in ips])
            if ips:
                self.addresses.setCurrentIndex(1)  # Default Copy to the first LAN URL.
                self.status.setText('运行中：允许局域网访问。')
            else:
                self.status.setText('运行中：未找到局域网 IPv4 地址。下方地址仅供本机使用。')
        else:
            self.status.setText('运行中：仅限本机访问。')
        self._update_controls()

    def _stop(self):
        if self.worker is not None:
            self.worker.requestInterruption()
            self.status.setText('正在停止…')
            self.addresses.clear()
            self._update_controls()

    def _finished(self):
        self.status.setText(self.worker.error or '本窗口的服务已停止。')
        self.worker.deleteLater()
        self.worker = None
        self.addresses.clear()
        self._update_controls()

    def shutdown(self):
        if self.worker is not None:
            self._stop()
            self.worker.wait()


class _StorageWipeWorker(QThread):
    log = pyqtSignal(str)
    finished = pyqtSignal(bool, str)

    def __init__(self, device, identity):
        super().__init__()
        self.device, self.identity = device, identity

    def run(self):
        try:
            publisher_wipe.wipe_storage(self.device, self.identity, self.log.emit)
        except Exception as exc:
            self.finished.emit(False, str(exc) or type(exc).__name__)
        else:
            self.finished.emit(True, '已校验空镜像表、次数账本和存储目录。开机 Logo 已恢复并回读校验。')


class FullWriter(DAPLinkManager):
    def __init__(self):
        no_disk = False
        if getattr(sys, 'frozen', False):
            from _nx_asset_key import EDITION
            no_disk = EDITION == 'nodisk'
        super().__init__(no_disk=no_disk)
        self.service_dialog = _ServiceDialog(self)
        if not self.no_disk:
            self.menuBar().addAction('镜像服务', self._show_service)
        self.wipe_action = self.menuBar().addAction('清空烧录器存储', self._on_wipe_storage)
        self._update_toolbar_state()
        QApplication.instance().aboutToQuit.connect(self.service_dialog.shutdown)

    def _update_toolbar_state(self):
        super()._update_toolbar_state()
        if hasattr(self, 'wipe_action'):  # The base constructor also updates the toolbar.
            self.wipe_action.setEnabled(self._connection_job is None and self._can_use_usb())

    def _on_wipe_storage(self):
        if self._connection_job is not None or not self._can_use_usb():
            return
        identity = self.device.identity
        try:
            serial = publisher_wipe.serial_for_confirmation(identity)
        except publisher_wipe.WipeError as exc:
            QMessageBox.warning(self, '无法清空', str(exc))
            return
        answer = QMessageBox.warning(
            self, '清空烧录器存储',
            f'确认清空序列号为 {serial} 的烧录器吗？\n\n'
            '将永久删除全部镜像、算法、OPT、显示文件、烧录次数和当前选择，'
            '重新格式化存储并恢复默认开机 Logo。此操作不可撤销。\n'
            '请确认连接的是目标烧录器，并保持供电直至校验完成。',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        if self._connection_job is not None or not self._can_use_usb() or self.device.identity != identity:
            QMessageBox.warning(self, '未执行清空', '确认期间连接已改变，请重新连接并确认目标烧录器。')
            return
        worker = _StorageWipeWorker(self.device, identity)
        worker.log.connect(self.statusBar().showMessage)
        try:
            self._start_worker(worker, self._wipe_done)
        except Exception as exc:
            self._wipe_done(False, str(exc))

    def _wipe_done(self, ok, message):
        if self.device.is_connected():
            self._show_connected()
        else:
            self._show_offline('等待烧录器重新连接…')
        self.statusBar().showMessage(message)
        if ok:
            QMessageBox.information(self, '清空完成', message)
        else:
            QMessageBox.warning(self, '清空烧录器存储', message)

    def _show_service(self):
        self.service_dialog.show()
        self.service_dialog.raise_()
        self.service_dialog.activateWindow()

    def closeEvent(self, event):
        super().closeEvent(event)
        if event.isAccepted():
            self.service_dialog.shutdown()
            self.service_dialog.close()


def main():
    configure_high_dpi()
    app = QApplication(sys.argv)
    app.setApplicationName('NX Writer')
    app.setStyle('Fusion')
    window = FullWriter()
    window.show()
    if '--start-lan-service' in sys.argv[1:]:
        window.service_dialog.lan.setChecked(True)
        window._show_service()
        window.service_dialog.start_button.click()
    elif '--start-local-service' in sys.argv[1:]:
        window.service_dialog.start_button.click()
    return app.exec_()


if __name__ == '__main__':
    sys.exit(main())
