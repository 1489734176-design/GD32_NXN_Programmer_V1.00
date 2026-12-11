import sys
from frozen_smoke import launch


def start():
    from license_activation import licensed_fleet_key
    key = licensed_fleet_key()
    if key is None:
        return 0  # Activation closed; the writer was not loaded.

    # The writer's existing local worker resolves this provider lazily, before
    # sealing. Never let this edition use the frozen factory key or source env.
    import publisher_secret
    publisher_secret.load_sealing_key = lambda: key

    from daplink_manager import DAPLinkManager
    from desktop_qt import configure_high_dpi
    from PyQt5.QtWidgets import QApplication, QLabel

    class CommercialWriter(DAPLinkManager):
        def __init__(self):
            super().__init__()
            self.setWindowTitle('NX Writer · 商用本地版')
            self.findChild(QLabel, 'productTitle').setText(self.windowTitle())
            for action in self.toolbar.actions():
                if action in (self.btn_disk, self.btn_firmware_upload) or action.isSeparator():
                    self.toolbar.removeAction(action)
            self.btn_remote_image.hide()

        def _on_disk(self, checked=False, *, close_after=False):
            return

        def _on_firmware_upload(self):
            return

        def _on_remote_image(self):
            return

    configure_high_dpi()
    app = QApplication(sys.argv)
    app.setApplicationName('NX Writer Commercial')
    app.setStyle('Fusion')
    window = CommercialWriter()
    window.show()
    return app.exec_()


if __name__ == '__main__':
    sys.exit(launch(start, 'CommercialWriter'))
