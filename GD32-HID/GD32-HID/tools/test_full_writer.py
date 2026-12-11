"""Offscreen GUI and loopback HTTP tests with an isolated key, DB and port."""
import http.client
import io
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from daplink_manager import DAPLinkManager  # Configure Qt plugin paths first.
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

import remote_image_client as client
import remote_image_dialog as remote_dialog
from remote_image_server import create_server
from test_remote_image import make_image



class FullWriterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import full_writer as writer
        self.writer = writer
        self.key = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'data' / 'publisher.key'
        self.enterContext(patch.object(client, 'DEFAULT_KEY_PATH', self.key))
        self.assertEqual(writer.SERVICE_PORT, urlsplit(client.DEFAULT_URL).port)
        # Port zero delegates port allocation to the OS; no tests take over port 8765.
        self.enterContext(patch.object(writer, 'SERVICE_PORT', 0))
        no_device = self.enterContext(patch('daplink_manager.DAPLinkDevice')).return_value
        no_device.is_connected.return_value = False
        no_device.connect.side_effect = ConnectionError('No simulated programmer connected')
        self.window = writer.FullWriter()
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.close)
        self.window.show()
        action, = [a for a in self.window.menuBar().actions() if a.text() == '镜像服务']
        self.assertTrue(action.isVisible())
        action.trigger()
        self.panel = self.window.service_dialog
        self.assertTrue(self.panel.isVisible())

    def until(self, predicate):
        end = time.monotonic() + 5
        while not predicate() and time.monotonic() < end:
            QTest.qWait(10)
        self.assertTrue(predicate(), self.panel.status.text())

    def start(self):
        self.panel.start_button.click()
        self.until(self.panel.copy_button.isEnabled)
        return self.panel.addresses.itemText(0)

    def stop(self):
        self.panel.stop_button.click()
        self.until(self.panel.start_button.isEnabled)

    def test_no_autostart_and_existing_manager_controls(self):
        self.assertIsInstance(self.window, DAPLinkManager)
        self.assertFalse(self.key.parent.exists())
        self.assertFalse(self.panel.lan.isChecked())
        self.assertTrue(self.panel.start_button.isEnabled())
        self.assertFalse(self.panel.stop_button.isEnabled())
        self.assertFalse(self.panel.copy_button.isEnabled())
        self.panel.close()
        self.window.cmb_image.setCurrentIndex(self.window.cmb_image.findData(0))
        self.assertTrue(self.window.btn_remote_image.isEnabled())

    def test_main_starts_service_only_with_explicit_switch(self):
        for flags in ([], ['--start-local-service'], ['--start-lan-service'],
                      ['--start-local-service', '--start-lan-service']):
            with self.subTest(flags=flags), patch.object(sys, 'argv', ['NX-Writer', *flags]), \
                 patch.object(self.writer, 'QApplication'), patch.object(self.writer, 'FullWriter') as window:
                self.writer.main()
                panel = window.return_value.service_dialog
                if flags:
                    panel.start_button.click.assert_called_once_with()
                else:
                    panel.start_button.click.assert_not_called()
                if '--start-lan-service' in flags:
                    panel.lan.setChecked.assert_called_once_with(True)
                    window.return_value._show_service.assert_called_once_with()
                    self.assertLess(panel.mock_calls.index(unittest.mock.call.lan.setChecked(True)),
                                    panel.mock_calls.index(unittest.mock.call.start_button.click()))
                else:
                    panel.lan.setChecked.assert_not_called()
                    window.return_value._show_service.assert_not_called()

    def test_publish_stop_and_restart_preserve_key_and_publication(self):
        url = self.start()
        self.assertEqual(urlsplit(url).hostname, '127.0.0.1')
        self.assertEqual(self.panel.addresses.count(), 1)
        self.assertFalse(self.panel.lan.isEnabled())
        self.assertFalse(self.panel.start_button.isEnabled())
        self.assertTrue(self.panel.stop_button.isEnabled())
        self.assertTrue(self.key.with_name('images.sqlite3').is_file())
        key = self.key.read_text('ascii').strip()
        self.assertNotIn(key, self.panel.status.text())
        image = make_image()
        published = client.RemoteImageClient(url, key, sealing_key=bytes(range(32))).publish(image, '012', 3)
        self.stop()
        self.assertFalse(self.panel.copy_button.isEnabled())
        self.assertTrue(self.panel.lan.isEnabled())
        # Reuse the same port to check that Stop really released the socket.
        with patch.object(self.writer, 'SERVICE_PORT', urlsplit(url).port):
            self.assertEqual(self.start(), url)
        self.assertEqual(client.RemoteImageClient(url).query(image.slot, '012'), published)
        self.assertEqual(self.key.read_text('ascii').strip(), key)

    def test_existing_service_survives_start_conflict_and_window_close(self):
        external_dir = self.key.parent.parent
        external = self.enterContext(create_server('127.0.0.1', 0, external_dir / 'external.db', 'external-key'))
        thread = threading.Thread(target=external.serve_forever, kwargs={'poll_interval': 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(external.shutdown)
        url = f'http://127.0.0.1:{external.server_port}'
        image = make_image()
        published = client.RemoteImageClient(url, 'external-key', sealing_key=bytes(range(32))).publish(image, '024', 2)
        with patch.object(self.writer, 'SERVICE_PORT', external.server_port):
            self.panel.start_button.click()
            self.until(self.panel.start_button.isEnabled)
        self.assertIn('端口', self.panel.status.text())
        self.assertFalse(self.panel.stop_button.isEnabled())
        self.assertFalse(self.key.exists())
        self.panel.close()
        logs = []

        def query(dialog):
            dialog.edit_code.setText('024')
            dialog.btn_query.click()
            self.until(lambda: dialog.worker is None)
            logs.append(dialog.log.toPlainText())

        self.window.cmb_image.setCurrentIndex(self.window.cmb_image.findData(image.slot))
        with patch.object(remote_dialog, 'DEFAULT_URL', url), \
             patch.object(remote_dialog, 'DEFAULT_KEY_PATH', self.key), \
             patch.object(remote_dialog.RemoteImageDialog, 'exec_', query):
            self.window._on_remote_image()
        self.assertIn('查询成功', logs[0])
        self.window.close()
        self.assertEqual(client.RemoteImageClient(url).query(image.slot, '024'), published)

    def test_lan_is_opt_in_and_selected_url_can_be_copied(self):
        # Capture the requested bind, but never expose a test DB on a real LAN.
        bindings = []
        bind = self.writer._MirrorServer.server_bind

        def loopback_bind(server):
            bindings.append(server.server_address[0])
            server.server_address = ('127.0.0.1', server.server_address[1])
            bind(server)

        with patch.object(self.writer._MirrorServer, 'server_bind', loopback_bind), \
             patch.object(self.writer, '_lan_ipv4_addresses', return_value=['192.168.5.23']):
            self.start()
            self.stop()
            self.panel.lan.click()
            loopback = self.start()
        self.assertEqual(bindings, ['127.0.0.1', '0.0.0.0'])
        expected = f'http://192.168.5.23:{urlsplit(loopback).port}'
        self.assertEqual(self.panel.addresses.currentText(), expected)
        with patch.object(QApplication, 'clipboard') as clipboard:
            self.panel.copy_button.click()
            clipboard.return_value.setText.assert_called_once_with(expected)
        self.stop()
        with patch.object(self.writer._MirrorServer, 'server_bind', loopback_bind), \
             patch.object(self.writer, '_lan_ipv4_addresses', return_value=[]):
            loopback = self.start()
        self.assertEqual(self.panel.addresses.count(), 1)
        self.assertEqual(urlsplit(self.panel.addresses.currentText()).hostname, '127.0.0.1')
        self.assertIn('仅供本机使用', self.panel.status.text())

    @unittest.skipUnless(os.name == 'nt', 'Winsock wildcard/specific-address overlap')
    def test_windows_reusable_wildcard_port_cannot_be_taken_over(self):
        # Occupy the wildcard address without listening or accepting LAN traffic.
        with socket.socket() as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            other.bind(('0.0.0.0', 0))
            with patch.object(self.writer, 'SERVICE_PORT', other.getsockname()[1]):
                self.panel.start_button.click()
                self.until(lambda: self.panel.copy_button.isEnabled() or self.panel.start_button.isEnabled())
            self.assertFalse(self.panel.stop_button.isEnabled())
            self.assertIn('端口', self.panel.status.text())

    def test_quit_during_startup_does_not_leave_a_listener(self):
        self.panel.start_button.click()
        worker = self.panel.worker
        self.app.aboutToQuit.emit()
        self.assertFalse(worker.isRunning())

    def test_busy_close_keeps_service_and_accepted_close_releases_it(self):
        addr = urlsplit(self.start())
        self.window._usb_busy = True
        try:
            self.assertFalse(self.window.close())
            conn = http.client.HTTPConnection(addr.hostname, addr.port, timeout=2)
            try:
                conn.request('GET', '/health')
                self.assertEqual(conn.getresponse().status, 200)
            finally:
                conn.close()
        finally:
            self.window._usb_busy = False
        with redirect_stderr(io.StringIO()) as errors, socket.create_connection((addr.hostname, addr.port), timeout=2) as partial:
            partial.sendall(b'POST /v5/query HTTP/1.0\r\n')
            self.assertTrue(self.window.close())
        self.assertFalse(self.panel.isVisible())
        self.assertEqual(errors.getvalue(), '')
        with self.assertRaises(OSError):
            socket.create_connection((addr.hostname, addr.port), timeout=0.3).close()

    def test_bad_key_is_not_replaced_or_reported_verbatim(self):
        self.key.parent.mkdir()
        invalid = b'secret-not-for-the-screen\ninvalid'
        self.key.write_bytes(invalid)
        self.panel.start_button.click()
        self.until(self.panel.start_button.isEnabled)
        self.assertIn('密钥', self.panel.status.text())
        self.assertNotIn('secret-not-for-the-screen', self.panel.status.text())
        self.assertFalse(self.panel.stop_button.isEnabled())
        self.assertEqual(self.key.read_bytes(), invalid)


if __name__ == '__main__':
    unittest.main()
