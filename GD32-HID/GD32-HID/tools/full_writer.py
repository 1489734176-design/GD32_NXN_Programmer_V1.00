"""NX Writer with opt-in local mirror hosting. Run with python full_writer.py."""
import ipaddress
import os
import socket
import sqlite3
import sys
import threading
from http.server import ThreadingHTTPServer

from daplink_manager import DAPLinkManager  # Sets the Qt plugin paths before importing Qt.
from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtNetwork import QAbstractSocket, QNetworkInterface
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel,
    QPushButton, QVBoxLayout,
)

import remote_image_client
from remote_image_server import Handler, ImageStore, load_or_create_key


SERVICE_PORT = 8765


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


class _MirrorServer(ThreadingHTTPServer):
    # Windows SO_REUSEADDR allows another server's live port to be rebound.
    allow_reuse_address = os.name != 'nt'
    allow_reuse_port = False
    daemon_threads = False
    timeout = 0.1

    def __init__(self, address):
        self._clients = set()
        self._lock = threading.Lock()
        super().__init__(address, Handler, bind_and_activate=False)

    def server_bind(self):
        if os.name == 'nt':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            host, port = self.server_address
            if host == '127.0.0.1' and port:
                # Winsock can shadow an existing wildcard listener with a specific
                # address. Check the whole port before binding; never listen on it.
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    probe.bind(('0.0.0.0', port))
        super().server_bind()

    def get_request(self):
        conn, address = super().get_request()
        with self._lock:
            self._clients.add(conn)
        return conn, address

    def close_request(self, request):
        with self._lock:
            self._clients.discard(request)
        super().close_request(request)

    def finish_request(self, request, client_address):
        try:
            super().finish_request(request, client_address)
        except ConnectionError:
            pass  # Peer disconnected, or Stop interrupted a partial request.

    def server_close(self):
        # No more accepts. Wake partially read HTTP requests, then join all handlers.
        with self._lock:
            for conn in self._clients:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        super().server_close()


class _ServiceThread(QThread):
    listening = pyqtSignal(int)

    def __init__(self, lan, parent):
        super().__init__(parent)
        self.host = '0.0.0.0' if lan else '127.0.0.1'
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


class _ServiceDialog(QDialog):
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
        self.lan.setToolTip('勾选后使用 HTTP 在所有 IPv4 接口监听。')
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


class FullWriter(DAPLinkManager):
    def __init__(self):
        super().__init__()
        self.service_dialog = _ServiceDialog(self)
        self.menuBar().addAction('镜像服务', self._show_service)
        QApplication.instance().aboutToQuit.connect(self.service_dialog.shutdown)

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
    app = QApplication(sys.argv)
    app.setApplicationName('NX Writer')
    app.setStyle('Fusion')
    window = FullWriter()
    window.show()
    if '--start-local-service' in sys.argv[1:]:
        window.service_dialog.start_button.click()
    return app.exec_()


if __name__ == '__main__':
    sys.exit(main())
