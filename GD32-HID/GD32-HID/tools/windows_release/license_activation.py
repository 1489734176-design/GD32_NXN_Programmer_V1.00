"""Local activation for the commercial writer. No USB or service access here."""
from pathlib import Path
import sys

from desktop_qt import configure_high_dpi
from PyQt5.QtWidgets import (QApplication, QDialog, QFileDialog, QHBoxLayout, QLabel,
                             QLineEdit, QMessageBox, QPushButton, QVBoxLayout)

from fleet_binding import FLEET_FILENAME, atomic_write, create_pair, fleet_file, load_fleet, restore_pair, store_fleet
from license_core import LicenseError, fleet_code, license_file, machine_code, read_license, verify_license

_MESSAGES = {
    'missing': '本机尚未激活。',
    'file': '无法读取或保存文件。请检查当前 Windows 用户的权限。',
    'format': '许可证文件格式不正确。',
    'signature': '许可证签名无效，请确认该文件由销售方签发。',
    'machine': '此许可证不适用于本机，请将机器码发给销售方。',
    'fleet': '许可证与当前烧录器配对批次不匹配，请检查批次码。',
    'fleet_missing': '尚未配置独立配对批次。请生成配对引导或恢复您自己的配对备份。',
    'fleet_file': '无法读取或解密本机配对材料。请恢复您自己的配对备份。',
    'not_yet': '许可证尚未生效，请检查系统日期。',
    'expired': '许可证已过期，请联系销售方续期。',
    'windows': '无法读取 Windows 机器标识，请联系支持。',
    'location': '无法定位当前用户的 Windows 本地应用数据目录。',
    'trust': '此版本的许可证校验配置不正确，请联系销售方。',
    'verifier': 'Windows 许可证签名校验不可用，请联系支持。',
}


class LicenseActivation(QDialog):
    def __init__(self, reason, machine, modulus, destination, key):
        super().__init__()
        self.failure_reason = reason
        self.machine, self.modulus, self.destination, self.key = machine, modulus, destination, key
        self.setWindowTitle('NX Writer · 商用本地版激活')
        self.resize(620, 240)
        layout = QVBoxLayout(self)
        instructions = QLabel('为自己的烧录器准备独立配对引导。只需把机器码和批次码发给销售方，'
                              '不要发送配对引导或密钥。导入 .nxlic 许可证后离线使用。')
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        self._code_row(layout, '机器码', machine)
        self.fleet_field = self._code_row(layout, '批次码', fleet_code(key) if key else None)
        self.message = QLabel(_MESSAGES[reason])
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        buttons = QHBoxLayout()
        can_pair = bool(machine and modulus and destination)
        for label, handler in (('生成配对引导', self._create_pair), ('恢复配对备份', self._restore_pair)):
            button = QPushButton(label)
            button.setEnabled(can_pair)
            button.clicked.connect(handler)
            buttons.addWidget(button)
        buttons.addStretch()
        self.import_button = QPushButton('导入许可证')
        self.import_button.setEnabled(can_pair and key is not None)
        self.import_button.clicked.connect(self._import_license)
        buttons.addWidget(self.import_button)
        close = QPushButton('关闭')
        close.clicked.connect(self.close)
        buttons.addWidget(close)
        layout.addLayout(buttons)

    def _code_row(self, layout, label, text):
        row = QHBoxLayout()
        row.addWidget(QLabel(label))
        field = QLineEdit(text or '')
        field.setReadOnly(True)
        row.addWidget(field, 1)
        copy = QPushButton('复制')
        copy.setEnabled(bool(text))
        field.textChanged.connect(lambda value: copy.setEnabled(bool(value)))
        copy.clicked.connect(lambda: QApplication.clipboard().setText(field.text()))
        row.addWidget(copy)
        layout.addLayout(row)
        return field

    def _confirm_pair_change(self):
        return self.key is None or QMessageBox.question(
            self, '更换本机配对批次', '旧配对引导不会被更改。请确认已备份；使用新批次需要相应的许可证和烧录器。',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes

    def _set_pair(self, key):
        store_fleet(self.destination.with_name(FLEET_FILENAME), key)
        self.key = key
        self.fleet_field.setText(fleet_code(key))
        self.import_button.setEnabled(True)
        self.message.setText('配对已保存在当前 Windows 用户下。请保管配对引导，再申请或导入对应的许可证。')

    def _create_pair(self):
        if not self._confirm_pair_change():
            return
        template, _ = QFileDialog.getOpenFileName(self, '选择未配对的出厂引导模板', '', 'BIN (*.bin)')
        if not template:
            return
        destination, _ = QFileDialog.getSaveFileName(self, '将私有配对引导保存到安全的本地位置',
                                                     'NX-Bootloader-Isolated.bin', 'BIN (*.bin)')
        if not destination:
            return
        try:
            self._set_pair(create_pair(Path(template), Path(destination)))
        except (OSError, ValueError):
            self.message.setText('无法生成或保存配对；请检查出厂模板和路径。若已得到新配对引导，可用「恢复配对备份」。')

    def _restore_pair(self):
        if not self._confirm_pair_change():
            return
        backup, _ = QFileDialog.getOpenFileName(self, '选择您自己的私有配对引导备份', '', 'BIN (*.bin)')
        if backup:
            try:
                self._set_pair(restore_pair(Path(backup)))
            except (OSError, ValueError):
                self.message.setText('无法恢复配对，请检查您自己的配对引导备份及 Windows 权限。')

    def _import_license(self):
        selected, _ = QFileDialog.getOpenFileName(self, '选择许可证', '', 'NX 许可证 (*.nxlic)')
        if not selected:
            return
        try:
            raw = read_license(Path(selected))
            verify_license(raw, self.modulus, self.machine, fleet_code(self.key))
            atomic_write(self.destination, raw)
        except (LicenseError, OSError) as exc:
            self.message.setText(_MESSAGES[str(exc) if isinstance(exc, LicenseError) else 'file'])
            return
        self.message.setText('许可证已验证并保存。请关闭此窗口后重新打开程序。')
        self.import_button.setEnabled(False)


def _public_modulus():
    try:
        from _nx_license_public import RSA_MODULUS
    except ImportError:
        raise LicenseError('trust') from None
    return RSA_MODULUS


def licensed_fleet_key():
    machine = modulus = destination = key = None
    try:
        machine = machine_code()
        modulus = _public_modulus()
        destination = license_file()
        key = load_fleet(fleet_file())
        verify_license(read_license(destination), modulus, machine, fleet_code(key))
    except LicenseError as exc:
        reason = str(exc)
    else:
        return key
    configure_high_dpi()
    app = QApplication(sys.argv)
    app.setStyle('Fusion')
    activation = LicenseActivation(reason, machine, modulus, destination, key)
    activation.show()
    app.exec_()
    return None
