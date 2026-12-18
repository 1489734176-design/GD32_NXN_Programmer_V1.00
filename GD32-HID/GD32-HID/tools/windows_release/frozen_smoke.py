"""Opt-in startup probe; normal startup and license enforcement are unchanged."""
import sys


def launch(start, expected_class):
    flag = sys.argv[1:2]
    if flag not in (['--nx-frozen-smoke'], ['--nx-frozen-smoke-locked']):
        return start()
    locked = flag == ['--nx-frozen-smoke-locked']
    if len(sys.argv) != 3 or (locked and expected_class != 'CommercialWriter'):
        return 2
    if locked:
        expected_class = 'LicenseActivation'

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
        from PyQt5.QtCore import QTimer, QT_VERSION_STR, Qt
        from PyQt5.QtGui import QGuiApplication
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
                    if not (app.testAttribute(Qt.AA_EnableHighDpiScaling) and app.testAttribute(Qt.AA_Use96Dpi)
                            and QGuiApplication.highDpiScaleFactorRoundingPolicy() == Qt.HighDpiScaleFactorRoundingPolicy.PassThrough):
                        raise RuntimeError('Missing per-monitor Qt DPI setup')
                    record['per_monitor_scaling'] = True
                    if locked:
                        if 'daplink_manager' in sys.modules or 'full_writer' in sys.modules:
                            raise RuntimeError('Writer loaded before commercial activation')
                        record.update(window=type(window).__name__, license_denial=window.failure_reason)
                        window.close()
                        return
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
                    assets = {'nxn_brand.png': hashlib.sha256((root / 'nxn_brand.png').read_bytes()).hexdigest()}
                    config = root / 'chip_config.json'
                    algorithm_dir = root / 'algorithms'
                    if config.exists() or algorithm_dir.exists() or (root / 'boot_logo.bin').exists():
                        raise RuntimeError('Private assets extracted in plaintext')
                    if expected_class in ('FullWriter', 'CommercialWriter'):
                        from writer_resources import read_resource
                        choices = [window.cmb_chip.itemText(i) for i in range(1, window.cmb_chip.count())]
                        if 'NX32F003TS' not in choices or not window._connection_timer.isActive():
                            raise RuntimeError('Missing 24-pin model or automatic discovery')
                        if any(a.text() in ('🔌 连接', '⏏ 断开') for a in window.toolbar.actions()):
                            raise RuntimeError('Manual connection actions still visible')
                        record['selectable_chips'] = choices
                        if expected_class == 'FullWriter':
                            from _nx_asset_key import EDITION
                            record['edition'] = EDITION
                            record['usb_disk'] = window.btn_disk is not None
                            disk_actions = [a for a in window.toolbar.actions() if a.text() == 'U盘']
                            if disk_actions != ([window.btn_disk] if record['usb_disk'] else []):
                                raise RuntimeError('Wrong maintenance disk toolbar configuration')
                            boxes = (window.cmb_chip, window.spin_quota, window.edit_image, window.edit_image_desc)
                            if len({(w.x(), w.width(), w.height()) for w in boxes}) != 1:
                                raise RuntimeError('Burn settings inputs are not aligned')
                            quota = window.spin_quota
                            if hasattr(window, 'chk_quota') or not quota.isEnabled() or quota.value() != 100:
                                raise RuntimeError('Burn limit must default to 100 without a toggle')
                            record['burn_limit'] = quota.value()
                            for typed, bound in [('0', 1), ('100001', 100000)]:
                                quota.selectAll()
                                quota.insert(typed)
                                if quota.value() != bound or quota.text() != str(bound):
                                    raise RuntimeError('Burn limit out of range')
                            quota.setValue(100)
                            record['rpo_defaults'] = {}
                            for model in ('NX32F001T', 'NX32F002TS', 'NX32F003TS'):
                                window.cmb_chip.setCurrentText(model)
                                if (window.cmb_chip.currentText() != model or not window.chk_opt.isChecked()
                                        or window._build_opt_bytes()[:2] != bytes.fromhex('7f80')):
                                    raise RuntimeError(f'{model}: read protection disabled by default')
                                record['rpo_defaults'][model] = window._get_field_value('RPO')
                            window.cmb_chip.setCurrentIndex(0)
                            window.edit_image.selectAll()
                            window.edit_image.insert('101')
                            if window.edit_image.text() != '99' or window._selected_slot() != 99:
                                raise RuntimeError('Slot limit mismatch')
                            record['menu_actions'] = [a.text() for a in window.menuBar().actions()]
                            if ('镜像服务' in record['menu_actions']) != (EDITION == 'full'):
                                raise RuntimeError('Wrong image service menu for this edition')
                            if (window.wipe_action not in window.menuBar().actions() or
                                    window.wipe_action.text() != '清空烧录器存储' or
                                    window.wipe_action in window.toolbar.actions()):
                                raise RuntimeError('Missing full-only storage maintenance menu action')
                            if not window.btn_remote_image.isVisible() or not hasattr(window, 'service_dialog'):
                                raise RuntimeError('Missing image publishing action')
                            # Exercise the real menu handlers in the frozen app without any server or device.
                            dialogs = record['publishing_dialogs'] = []
                            record['publisher_key_fields'] = []
                            checks = []
                            upload = window.btn_firmware_upload
                            if EDITION == 'nodisk':
                                if upload is not None or any(a.text() == '上传升级文件' for a in window.toolbar.actions()):
                                    raise RuntimeError('NoDisk contains firmware upload action')
                                if window.statusBar().currentMessage():
                                    raise RuntimeError('NoDisk should start with an empty status bar')
                                window._import_phase('test phase')
                                if window.statusBar().currentMessage() != '进行中':
                                    raise RuntimeError('NoDisk shows detailed download status')
                            else:
                                if upload not in window.toolbar.actions() or not upload.isVisible():
                                    raise RuntimeError('Missing internal firmware upload action')
                                checks.append((upload.trigger, ('btn_open', 'btn_upload')))
                            checks.append((window.btn_remote_image.click, ('btn_publish', 'btn_query', 'btn_pull')))
                            for trigger, controls in checks:
                                def check_dialog(controls=controls):
                                    dialog = app.activeModalWidget()
                                    if dialog is not None:
                                        if hasattr(dialog, 'edit_key'):
                                            record['publisher_key_fields'].append(type(dialog).__name__)
                                        if all(hasattr(dialog, name) and getattr(dialog, name).isVisible()
                                               for name in (*controls, 'edit_server', 'edit_code')):
                                            dialogs.append(type(dialog).__name__)
                                        dialog.reject()

                                QTimer.singleShot(0, check_dialog)
                                trigger()
                            assets['boot_logo.bin'] = hashlib.sha256(read_resource('boot_logo.bin')).hexdigest()
                        else:
                            if ((expected_class == 'CommercialWriter' and window.btn_disk in window.toolbar.actions())
                                    or window.btn_firmware_upload in window.toolbar.actions()
                                    or window.btn_remote_image.isVisible() or hasattr(window, 'wipe_action')
                                    or hasattr(window, 'service_dialog') or (root / 'boot_logo.bin').exists()):
                                raise RuntimeError('Factory-only action or asset in the commercial writer')
                            if (not window.btn_inject_program.isVisible()
                                    or window.btn_load_program not in window.toolbar.actions()
                                    or window.btn_opt_page not in window.toolbar.actions()):
                                raise RuntimeError('Commercial writer is missing local programming controls')
                        from publisher_secret import load_sealing_key
                        key = load_sealing_key()
                        if expected_class == 'CommercialWriter':
                            from license_core import fleet_code
                            record['isolated_fleet'] = fleet_code(key)
                        from local_program import LoadedProgram
                        from publisher_seal import seal_image
                        from uuid import UUID
                        from remote_image_device import install_image
                        assets['chip_config.json'] = hashlib.sha256(read_resource('chip_config.json')).hexdigest()
                        probe = LoadedProgram('check.bin', bytes(range(64)))
                        record['chips'] = window.opt_config.get_chip_models()
                        for model in record['chips']:
                            sample = probe.as_remote_image(1, model, '', False, False, 0, None)
                            assets['algorithms/' + sample.algorithm_name] = hashlib.sha256(sample.algorithm).hexdigest()
                        # Compare the actual native sealing implementation to a build-side test vector.
                        sample = probe.as_remote_image(1, 'NX32F003TS', '', False, False, 0, None)
                        package, _ = seal_image(sample, key, UUID(os.environ['NX_SMOKE_REVISION']))
                        record['seal_check'] = hashlib.sha256(package).hexdigest()
                        if expected_class == 'FullWriter':
                            import struct
                            from publisher_seal import seal_firmware
                            payload = struct.pack('<II', 0x20001000, 0x0800C009) + bytes(range(64))
                            firmware, _ = seal_firmware(payload, 'DAPlink.bin', key, UUID(os.environ['NX_SMOKE_REVISION']))
                            record['firmware_check'] = hashlib.sha256(firmware).hexdigest()
                    elif (root / 'nx.assets').exists():
                        raise RuntimeError('Unexpected protected data in pull-only client')
                    record.update(platform=platform, window=type(window).__name__, title=window.windowTitle(),
                                  brand_size=[image.width(), image.height()],
                                  assets=assets, usb_discovery='disabled', network='disabled')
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
