"""Opt-in startup probe for the two windowed bootloaders; normal startup is untouched."""
import sys


def launch(start, expected_class):
    if sys.argv[1:2] != ['--nx-frozen-smoke']:
        return start()
    if len(sys.argv) != 3:
        return 2

    import hashlib
    import json
    import os
    from pathlib import Path
    import traceback

    receipt = Path(sys.argv[2]).resolve()
    del sys.argv[1:]
    record = {'ok': False, 'expected_window': expected_class, 'cwd': os.getcwd()}
    try:
        root = Path(sys._MEIPASS).resolve()
        record['extraction_directory'] = str(root)
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        from PyQt5.QtCore import QTimer, QT_VERSION_STR
        from PyQt5.QtGui import QImage
        from PyQt5.QtWidgets import QApplication
        import usb.core
        import libusb_package

        dll = libusb_package.get_library_path()
        backend = libusb_package.get_libusb1_backend()
        if dll is None or backend is None:
            raise RuntimeError('Packaged libusb backend did not initialize')
        loaded = Path(backend.lib._name).resolve()
        if not loaded.samefile(root / 'libusb_package' / 'libusb-1.0.dll') or not loaded.samefile(dll):
            raise RuntimeError(f'USB backend did not load its bundled DLL: {loaded}')
        record.update(dll=loaded.relative_to(root).as_posix(), backend=type(backend).__module__, qt=QT_VERSION_STR)

        # Install before importing either application: even a startup connection timer
        # can never obtain a real device. Verify the real backend above without finding one.
        def no_devices(*args, find_all=False, **kwargs):
            return iter(()) if find_all else None

        usb.core.find = no_devices
        type(backend).enumerate_devices = lambda self: iter(())

        def deny_network(event, args):
            if event in ('socket.bind', 'socket.connect', 'socket.getaddrinfo', 'socket.sendto'):
                raise RuntimeError(f'Network disabled in smoke mode: {event}')

        sys.addaudithook(deny_network)
        original_exec = QApplication.exec_

        def run_until_shown(*args):
            app = QApplication.instance()

            def inspect():
                try:
                    platform = app.platformName()
                    if platform != 'offscreen':
                        raise RuntimeError(f'Unexpected Qt platform: {platform}')
                    matches = [w for w in app.topLevelWidgets()
                               if type(w).__name__ == expected_class and w.isVisible()]
                    if len(matches) != 1:
                        raise RuntimeError(f'Expected one shown {expected_class}; got {len(matches)}')
                    window, = matches
                    if expected_class == 'CustomerWriter':
                        if hasattr(window, 'btn_disk') or hasattr(window, 'wipe_action'):
                            raise RuntimeError('Publisher maintenance action in customer window')
                        controls = ('address', 'slot', 'code', 'query', 'pull', 'upgrade', 'details', 'log')
                        for name in controls:
                            getattr(window, name)
                        record['customer_controls'] = controls
                    image = QImage(str(root / 'nxn_brand.png'))
                    if image.isNull():
                        raise RuntimeError('Missing or unreadable brand image')
                    assets = [root / 'nxn_brand.png']
                    config = root / 'chip_config.json'
                    algorithm_dir = root / 'algorithms'
                    if expected_class == 'FullWriter':
                        if window.btn_disk not in window.toolbar.actions() or window.btn_disk.text() != 'U盘':
                            raise RuntimeError('Missing publisher disk action')
                        if (window.wipe_action not in window.menuBar().actions() or
                                window.wipe_action.text() != '清空烧录器存储' or
                                window.wipe_action in window.toolbar.actions()):
                            raise RuntimeError('Missing full-only storage maintenance menu action')
                        if window.btn_firmware_upload not in window.toolbar.actions():
                            raise RuntimeError('Missing firmware upload action')
                        from publisher_secret import load_sealing_key
                        load_sealing_key()
                        record['release_seal_loaded'] = True
                        chips = json.loads(config.read_bytes())
                        algos = sorted(algorithm_dir.glob('*.bin'))
                        if not chips or not algos:
                            raise RuntimeError('Missing full-writer chip data')
                        assets.extend([config, root / 'boot_logo.bin', *algos])
                        record['chips'] = sorted(chips)
                    elif config.exists() or algorithm_dir.exists() or (root / 'boot_logo.bin').exists():
                        raise RuntimeError('Client extracted full-writer chip data')
                    record.update(platform=platform, window=type(window).__name__, title=window.windowTitle(),
                                  brand_size=[image.width(), image.height()],
                                  assets={p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                                          for p in assets}, usb_discovery='disabled', network='disabled')
                    window.close()
                except BaseException:
                    record['qt_error'] = traceback.format_exc()
                finally:
                    app.quit()

            QTimer.singleShot(0, inspect)
            return original_exec()

        QApplication.exec_ = QApplication.exec = staticmethod(run_until_shown)
        try:
            code = start()
        except SystemExit as exc:
            code = exc.code
        if code not in (None, 0) or 'window' not in record or 'qt_error' in record:
            raise RuntimeError(f'GUI startup did not pass (exit={code})')
        record['ok'] = True
    except BaseException:
        record['error'] = traceback.format_exc()
    receipt.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
    return 0 if record['ok'] else 1
