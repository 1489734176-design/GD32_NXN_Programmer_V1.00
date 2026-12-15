# 固件次数独立保存到设备；重新导入只加载当前导入文件的次数，不影响其他固件。
#!/usr/bin/env python3
"""
NX Writer
PyQt5 GUI for configuring and injecting target firmware into a GD32 DAPLink programmer.

Usage:
    python daplink_manager.py

Requires: PyQt5, pyusb, libusb-package
    pip install PyQt5 pyusb libusb-package
"""

import sys
import os
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from desktop_qt import ScreenFitMixin, configure_high_dpi

import usb.core
import usb.util

from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QToolBar, QAction, QActionGroup, QPushButton, QLabel, QProgressBar, QFileDialog,
    QMessageBox, QFrame,
    QLineEdit, QComboBox, QScrollArea, QGroupBox, QRadioButton,
    QButtonGroup, QCheckBox, QGridLayout, QListView, QLayout, QSizePolicy,
    QStackedWidget, QStyle, QStyleOptionButton, QStyleOptionFocusRect,
)
from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal, QSize, QRectF
from PyQt5.QtGui import QIcon, QFont, QPixmap, QPainter, QColor, QValidator

from opt_config import OptConfig, CHIP_DISPLAY_NAMES, decode_opt_bin, encode_opt_bin, opt_bin_size
from local_program import LoadedProgram
from note_font import NOTE_MAX_GBK

# 无 U 盘版在打包时排除此模块，界面和调用入口同步关闭。
try:
    import publisher_disk
except ModuleNotFoundError as exc:
    if exc.name != 'publisher_disk':
        raise
    publisher_disk = None
from image_tool import IMAGE_SLOTS, display_program_name, sum32
from probe_device import BURN_QUOTA_MAX, DAPLinkDevice, ProgrammerNotFound

# ─── Worker Threads ─────────────────────────────────────────────────────────────

class ConnectionWorker(QThread):
    def __init__(self, device, *, allow_replacement=False):
        super().__init__()
        self.device = device
        self.probe = device.is_connected()
        self.identity = device.identity
        self.allow_replacement = allow_replacement
        self.not_found = False
        self.error = ''

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            if self.probe:
                try:
                    self.device.check_status()
                except Exception:
                    self.device.disconnect()
                    raise
            elif self.allow_replacement:
                self.device.connect(allow_replacement=True)
            else:
                self.device.connect()
        except Exception as exc:
            self.not_found = isinstance(exc, ProgrammerNotFound)
            self.error = str(exc) or type(exc).__name__


class MaintenanceDiskWorker(QThread):
    finished = pyqtSignal(object, str)  # verified disk after open, None after eject

    def __init__(self, device, disk):
        super().__init__()
        self.device = device
        self.disk = disk

    def run(self):
        try:
            if self.disk is None:
                result = publisher_disk.open_disk(self.device)
            else:
                publisher_disk.eject_disk(self.disk)
                result = None
        except publisher_disk.DiskGone as exc:
            self.finished.emit(None, str(exc))
        except Exception as exc:
            self.finished.emit(self.disk, str(exc) or type(exc).__name__)
        else:
            self.finished.emit(result, "")


def _note_for_text(text):
    """Build the 16x16 note bank and the ASCII record description."""
    if not text:
        return b"", ""
    from note_font import ascii_fallback, build_note
    bank, _, _, _ = build_note(text)
    return bank, ascii_fallback(text)


class LocalImageWorker(QThread):
    """Seal the local snapshot in memory; only the display metadata travels in plaintext."""
    progress = pyqtSignal(int, int)
    log = pyqtSignal(str)
    finished = pyqtSignal(bool, str)

    def __init__(self, device, slot, image, display_name):
        super().__init__()
        self.device = device
        self.slot = slot
        self.image = image
        self.display_name = display_name
        self.installed = None
        self.timings = {}
        self.elapsed = 0.0

    def run(self):
        start = since = perf_counter()
        stage = "检查烧录器"
        last_percent = -1

        def phase(label):
            nonlocal stage, since, last_percent
            now = perf_counter()
            self.timings[stage] = self.timings.get(stage, 0.0) + now - since
            stage, since, last_percent = label, now, -1
            if label:
                self.log.emit(label + "…")

        def transfer(sent, total):
            nonlocal last_percent
            percent = sent * 100 // total
            if percent != last_percent:
                last_percent = percent
                self.progress.emit(sent, total)

        try:
            self.device.ensure_connection()
            self.device.check_sealed_image_support()
            if self.device.get_burn_quota()["fault"]:
                raise RuntimeError("设备烧录次数账本异常，请先执行「清空烧录器存储」")

            from publisher_seal import seal_image
            from publisher_secret import load_sealing_key
            from remote_image_device import install_image
            from sealed_image import SealedImage

            phase("加密镜像")
            package, summary = seal_image(self.image, load_sealing_key(), uuid4())
            sealed = SealedImage.decode(package, summary)
            bank = None
            if self.display_name != display_program_name(self.slot, self.image.program_name):
                from note_font import build_filename
                bank = build_filename(self.display_name, sum32(self.image.program))
            self.installed = install_image(self.device, self.slot, sealed, sealed_info=summary,
                                           name_bank=bank, progress=transfer, phase=phase)
        except Exception as exc:
            ok, message = False, str(exc) or type(exc).__name__
        else:
            ok, message = True, self.installed.warning or ""
        phase("")
        self.elapsed = since - start
        self.finished.emit(ok, message)


# ─── Main Window ───────────────────────────────────────────────────────────────

class ScrollSafeCombo(QComboBox):
    def wheelEvent(self, event):
        event.ignore()  # 留给外层滚动区；滚轮不提交配置变更。


class LimitedNumber(QValidator):
    """键入和粘贴都按完整数字限幅，避免超限时只拒绝最后一位。"""
    def __init__(self, maximum, parent, minimum=0):
        super().__init__(parent)
        self.minimum = minimum
        self.maximum = maximum

    def validate(self, text, pos):
        if text and (not text.isascii() or not text.isdigit()):
            return self.Invalid, text, pos
        digits = text.lstrip('0')
        if len(digits) > len(str(self.maximum)) or int(digits or '0') > self.maximum:
            text = str(self.maximum)
            pos = len(text)
        elif text and int(digits or '0') < self.minimum:
            text = str(self.minimum)
            pos = len(text)
        return self.Acceptable, text, pos


class NumberEdit(QLineEdit):
    """无箭头的数字框，清空后离开时恢复上次有效值，避免误写 000。"""
    def __init__(self, maximum, initial=0, *, minimum=0):
        super().__init__()
        self.setValidator(LimitedNumber(maximum, self, minimum))
        self.textChanged.connect(self._remember)
        self.editingFinished.connect(lambda: self.setValue(self.value()))
        self.setValue(initial)

    def _remember(self, text):
        if text and text.isascii() and text.isdigit():
            digits = text.lstrip('0') or '0'
            bounds = self.validator()
            value = bounds.maximum if len(digits) > len(str(bounds.maximum)) else int(digits)
            self._value = max(bounds.minimum, min(value, bounds.maximum))

    def setValue(self, value):
        self.setText(str(max(self.validator().minimum, min(value, self.validator().maximum))))

    def value(self):
        return self._value


class NoteValidator(QValidator):
    def validate(self, text, pos):
        try:
            allowed = len(text.encode('gbk')) <= NOTE_MAX_GBK
        except UnicodeEncodeError:
            allowed = False
        return (self.Acceptable if allowed else self.Invalid), text, pos


class OptIncludeSwitch(QCheckBox):
    # Keep checkbox keyboard/accessibility behavior; only replace its indicator.
    _track_width = 40
    _track_height = 22
    _gap = 9

    def sizeHint(self):
        metrics = self.fontMetrics()
        return QSize(self._track_width + self._gap + metrics.horizontalAdvance(self.text()) + 5,
                     max(self._track_height, metrics.height()) + 8)

    minimumSizeHint = sizeHint

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        track = QRectF(2, (self.height() - self._track_height) / 2,
                       self._track_width, self._track_height)
        checked = self.isChecked()
        color = '#aeb9c6' if not self.isEnabled() else ('#238457' if checked else '#78899d')
        painter.setBrush(QColor(color))
        radius = track.height() / 2
        painter.drawRoundedRect(track, radius, radius)
        diameter = track.height() - 6
        x = track.right() - diameter - 3 if checked else track.left() + 3
        painter.setBrush(QColor('#ffffff'))
        painter.drawEllipse(QRectF(x, track.top() + 3, diameter, diameter))

        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.rect = self.rect().adjusted(self._track_width + self._gap, 0, -2, 0)
        self.style().drawControl(QStyle.CE_CheckBoxLabel, option, painter, self)
        if self.hasFocus():
            focus = QStyleOptionFocusRect()
            focus.initFrom(self)
            focus.rect = self.rect().adjusted(0, 0, -1, -1)
            self.style().drawPrimitive(QStyle.PE_FrameFocusRect, focus, painter, self)


class DAPLinkManager(ScreenFitMixin, QMainWindow):
    def __init__(self, *, device=None, auto_connect=True, no_disk=False):
        super().__init__()
        self.no_disk = no_disk
        self.device = device if device is not None else DAPLinkDevice()
        self.worker = None

        # OPT configuration
        self.opt_config = OptConfig()
        self.current_chip = None
        self.current_model = ''
        self.loaded_program = None
        self.import_in_progress = False
        self._auto_connect = auto_connect
        self._closing = False
        self._connection_job = None
        self._allow_idle_replacement = False
        self._maintenance_disk = None
        self._maintenance_pin = False
        self._remote_dialog = None
        self._usb_busy = False
        self._opt_widgets = {}
        self._opt_settings = {}  # 按芯片保留本次运行的字段和包含开关，不写入磁盘。
        self._connection_timer = QTimer(self)
        self._connection_timer.setInterval(2000)
        self._connection_timer.timeout.connect(self._poll_connection)
        self._startup_connection_timer = QTimer(self)
        self._startup_connection_timer.setSingleShot(True)
        self._startup_connection_timer.timeout.connect(self._poll_connection)

        self.setWindowTitle("NX Writer")
        self.setFont(QFont("Microsoft YaHei", 12))
        self.control_height = 36  # Logical minimum; layouts may grow with their text.
        self.resize(1000, 760)

        self._init_ui()
        self._apply_style()
        self._update_toolbar_state()
        if auto_connect:
            self._show_offline("正在查找烧录器…")
            self._connection_timer.start()
            self._startup_connection_timer.start(0)

    def _init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)
        layout.addWidget(self._build_banner())
        self._build_toolbar()
        layout.addWidget(self.toolbar)

        self.pages = QStackedWidget()
        self.main_page = self._build_main_page()
        self.opt_page = self._build_opt_page()
        self.pages.addWidget(self.main_page)
        self.pages.addWidget(self.opt_page)
        self.pages.currentChanged.connect(self._sync_page_buttons)
        self._sync_page_buttons()
        layout.addWidget(self.pages, 1)
        self.statusBar().showMessage("" if self.no_disk else "就绪")

    def _build_toolbar(self):
        self.toolbar = QToolBar("主工具栏")
        self.toolbar.setIconSize(QSize(20, 20))
        self.toolbar.setMovable(False)

        self.btn_disk = None
        if not self.no_disk and publisher_disk is not None:
            self.btn_disk = QAction("U盘", self)
            self.btn_disk.triggered.connect(self._on_disk)
            self.toolbar.addAction(self.btn_disk)
            self.toolbar.addSeparator()

        page_actions = QActionGroup(self)
        self.btn_main_page = QAction("主界面", page_actions)
        self.btn_main_page.setCheckable(True)
        self.btn_main_page.triggered.connect(self._show_main_page)
        self.toolbar.addAction(self.btn_main_page)

        self.btn_load_program = QAction("打开Flash文件", self)
        self.btn_load_program.setToolTip("选择 BIN 或 HEX，将 FLASH 主程序保存在上位机内存中。")
        self.btn_load_program.triggered.connect(self._on_load_program)
        self.toolbar.addAction(self.btn_load_program)

        self.btn_opt_page = QAction("OPT 配置", page_actions)
        self.btn_opt_page.setCheckable(True)
        self.btn_opt_page.setToolTip("配置当前芯片的选项字节。")
        self.btn_opt_page.triggered.connect(self._show_opt_page)
        self.toolbar.addAction(self.btn_opt_page)

        self.btn_firmware_upload = None
        if not self.no_disk:
            self.btn_firmware_upload = QAction("上传升级文件", self)
            self.btn_firmware_upload.setToolTip("选择烧录器固件 DAPlink.bin，加密后上传到镜像服务，客户凭提取码升级。")
            self.btn_firmware_upload.triggered.connect(self._on_firmware_upload)
            self.toolbar.addAction(self.btn_firmware_upload)

    def _build_banner(self):
        self.banner = QFrame()
        self.banner.setObjectName("banner")
        banner_layout = QHBoxLayout(self.banner)
        banner_layout.setContentsMargins(14, 4, 14, 4)
        wordmark = QPixmap(os.path.join(os.path.dirname(__file__), 'nxn_brand.png'))
        logo = wordmark.copy(0, 0, wordmark.height(), wordmark.height())
        self.setWindowIcon(QIcon(logo))
        # Leave the source at full resolution; QLabel paints it for the current screen.
        brand = QLabel()
        brand.setFixedSize(44, 44)
        brand.setScaledContents(True)
        brand.setPixmap(logo)
        banner_layout.addWidget(brand)
        product = QLabel(self.windowTitle())
        product.setObjectName("productTitle")
        banner_layout.addWidget(product)
        banner_layout.addStretch()
        self.lbl_status_icon = QLabel("●")
        self.lbl_status_icon.setObjectName("connectionDot")
        self.lbl_status_icon.setStyleSheet("color: #e74c3c;")
        self.lbl_status_text = QLabel("未连接")
        self.lbl_status_text.setObjectName("connectionStatus")
        banner_layout.addWidget(self.lbl_status_icon)
        banner_layout.addWidget(self.lbl_status_text)
        return self.banner

    def _build_main_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        # Allow the settings to scroll on small/large-font windows without moving the actions.
        self.main_scroll = QScrollArea()
        self.main_scroll.setObjectName("mainScroll")
        self.main_scroll.setWidgetResizable(True)
        settings = QWidget()
        settings.setObjectName("mainSettings")
        settings_layout = QVBoxLayout(settings)
        settings_layout.setContentsMargins(0, 0, 0, 0)
        settings_layout.setSpacing(12)
        settings_layout.addWidget(self._build_burn_settings())
        settings_layout.addWidget(self._build_data_summary())
        settings_layout.addStretch()
        self.main_scroll.setWidget(settings)
        layout.addWidget(self.main_scroll, 1)

        self.lbl_loaded_program = QLabel("文件名：尚未打开文件")
        self.lbl_loaded_program.setObjectName("programFile")
        self.lbl_loaded_program.setTextFormat(Qt.PlainText)
        self.lbl_loaded_program.setAlignment(Qt.AlignCenter)
        self.lbl_loaded_program.setWordWrap(True)
        self.lbl_loaded_program.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lbl_loaded_program.setMinimumHeight(self.control_height + 6)
        layout.addWidget(self.lbl_loaded_program)

        actions = QHBoxLayout()
        actions.setSpacing(10)
        self.btn_remote_image = QPushButton("云端镜像推取")
        self.btn_remote_image.setObjectName("cloudAction")
        self.btn_remote_image.setToolTip("推送、查询或拉取所选镜像号。查询可在未连接烧录器时使用。")
        self.btn_remote_image.clicked.connect(self._on_remote_image)
        self.btn_inject_program = QPushButton()
        self.btn_inject_program.setObjectName("downloadAction")
        self.btn_inject_program.clicked.connect(self._on_inject_program)
        for button in (self.btn_remote_image, self.btn_inject_program):
            button.setMinimumHeight(max(48, self.control_height + 12))
            actions.addWidget(button, 1)
        layout.addLayout(actions)

        self.progress = QProgressBar()
        self.progress.setVisible(False)
        layout.addWidget(self.progress)
        return page

    def _build_burn_settings(self):
        frame = QFrame()
        frame.setProperty("panel", True)
        chip_bar = QGridLayout(frame)
        chip_bar.setContentsMargins(12, 10, 12, 10)
        chip_bar.setHorizontalSpacing(12)
        chip_bar.setVerticalSpacing(12)
        # 四个输入框共用一列，右侧保留次数开关和覆盖提醒。
        chip_bar.setColumnStretch(1, 4)
        chip_bar.setColumnStretch(3, 1)
        # 芯片显示别名和内部配置键分开，切换型号本身不访问设备。
        chip_bar.addWidget(QLabel("芯片型号："), 0, 0)
        self.cmb_chip = ScrollSafeCombo()
        self.cmb_chip.setView(QListView())
        self.cmb_chip.addItem("请选择芯片")
        for model in self.opt_config.get_chip_models():
            self.cmb_chip.addItem(CHIP_DISPLAY_NAMES.get(model, model), model)
            pins = self.opt_config.get_pin_count(model)
            if pins is not None:
                self.cmb_chip.setItemData(self.cmb_chip.count() - 1, f"{pins} 引脚", Qt.ToolTipRole)
        self.cmb_chip.currentIndexChanged.connect(self._on_chip_changed)
        chip_bar.addWidget(self.cmb_chip, 0, 1)

        self.chk_channel_b = QCheckBox("启用通道 B（双通道烧录）")
        self.chk_channel_b.setToolTip("不勾选时仅使用通道 A；勾选后两路可独立烧录。")
        chip_bar.addWidget(QLabel("烧录通道："), 1, 0)
        chip_bar.addWidget(self.chk_channel_b, 1, 1)

        chip_bar.addWidget(QLabel("烧录次数："), 2, 0)
        self.spin_quota = NumberEdit(BURN_QUOTA_MAX, 100, minimum=1)
        self.spin_quota.setAccessibleName("烧录次数")
        self.spin_quota.setToolTip(f"默认 100 次，可设置为 1–{BURN_QUOTA_MAX} 次。")
        chip_bar.addWidget(self.spin_quota, 2, 1)

        chip_bar.addWidget(QLabel("镜像号："), 3, 0)
        self.edit_image = NumberEdit(IMAGE_SLOTS - 1)
        self.edit_image.setAccessibleName("镜像号")
        self.edit_image.setToolTip(f"输入 0–{IMAGE_SLOTS - 1}。下载或从云端拉取会覆盖所选槽并切换到该镜像。")
        self.edit_image.textChanged.connect(self._update_toolbar_state)
        chip_bar.addWidget(self.edit_image, 3, 1)
        hint = QLabel("下载会覆盖所选镜像号")
        hint.setObjectName("fieldHint")
        chip_bar.addWidget(hint, 3, 2)

        chip_bar.addWidget(QLabel("烧录说明："), 4, 0)
        self.edit_image_desc = QLineEdit()
        self.edit_image_desc.setAccessibleName("烧录说明")
        self.edit_image_desc.setMaxLength(NOTE_MAX_GBK)
        self.edit_image_desc.setValidator(NoteValidator(self.edit_image_desc))
        self.edit_image_desc.setPlaceholderText("选填，最多 32 个汉字或等宽字符")
        self.edit_image_desc.setToolTip("保存最多 32 个汉字（64 字节）。烧录器每行显示 15 个汉字，"
                                        "共两行，超出部分仅保存。")
        chip_bar.addWidget(self.edit_image_desc, 4, 1)
        for field in (self.cmb_chip, self.spin_quota, self.edit_image, self.edit_image_desc):
            field.setMinimumWidth(240)
            field.setMaximumWidth(540)
            field.setFixedHeight(max(self.control_height, self.fontMetrics().height() + 12))
        return frame

    def _build_data_summary(self):
        self.data_summary = QFrame()
        self.data_summary.setProperty("panel", True)
        layout = QGridLayout(self.data_summary)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setHorizontalSpacing(12)
        layout.setVerticalSpacing(8)
        layout.setColumnStretch(1, 1)
        title = QLabel("数据信息")
        title.setObjectName("sectionTitle")
        layout.addWidget(title, 0, 0, 1, 2)
        self.lbl_flash_size = QLabel("—")
        self.lbl_flash_used = QLabel("—")
        self.lbl_file_checksum = QLabel("--------")
        for row, (text, value) in enumerate((
            ("FLASH 大小：", self.lbl_flash_size),
            ("已用 FLASH：", self.lbl_flash_used),
            ("文件 SUM32：", self.lbl_file_checksum),
        ), start=1):
            layout.addWidget(QLabel(text), row, 0)
            layout.addWidget(value, row, 1)
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_file_checksum.setToolTip("当前载入的 FLASH 主程序 SUM32；HEX 填洞计入，不含 OPT 与算法。")
        return self.data_summary

    def _build_opt_page(self):
        page = QFrame()
        page.setProperty("panel", True)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        self.lbl_opt_model = QLabel("OPT 配置")
        self.lbl_opt_model.setObjectName("sectionTitle")
        layout.addWidget(self.lbl_opt_model)

        self.opt_preview_row = QWidget()
        preview_layout = QHBoxLayout(self.opt_preview_row)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.setSpacing(10)
        preview_label = QLabel("OPT 数据预览：")
        preview_layout.addWidget(preview_label)
        self.lbl_opt_preview = QLineEdit()
        self.lbl_opt_preview.setObjectName("optPreview")
        self.lbl_opt_preview.setReadOnly(True)
        self.lbl_opt_preview.setMinimumHeight(self.control_height)
        preview_label.setBuddy(self.lbl_opt_preview)
        preview_layout.addWidget(self.lbl_opt_preview, 1)
        self.lbl_rdp_state = QLabel()
        self.lbl_rdp_state.setContentsMargins(8, 0, 8, 0)
        self.lbl_rdp_state.setToolTip("当前 OPT 配置预览，不是芯片回读结果。")
        self.lbl_rdp_state.setAlignment(Qt.AlignCenter)
        self.lbl_rdp_state.setMinimumHeight(self.control_height)
        preview_layout.addWidget(self.lbl_rdp_state)
        layout.addWidget(self.opt_preview_row)

        controls = QHBoxLayout()
        controls.setSpacing(10)
        self.btn_opt_reset = QPushButton("全部恢复默认值")
        self.btn_opt_reset.setToolTip("仅恢复当前芯片的配置位，不改变包含 OPT 开关。")
        self.btn_opt_reset.clicked.connect(self._on_reset_opt)
        self.btn_opt_load = QPushButton("从文件中载入")
        self.btn_opt_load.setToolTip("载入当前芯片的 OPT BIN 并更新配置位，不写入设备。")
        self.btn_opt_load.clicked.connect(self._on_load_opt)
        self.chk_opt = OptIncludeSwitch("包含 OPT")
        self.chk_opt.setToolTip("开启时，下载或发布镜像包含这份 OPT。关闭不清除配置位。")
        for button in (self.btn_opt_reset, self.btn_opt_load, self.chk_opt):
            button.setMinimumHeight(self.control_height)
            controls.addWidget(button)
        controls.addStretch()
        layout.addLayout(controls)

        self.opt_scroll = QScrollArea()
        self.opt_scroll.setObjectName("optScroll")
        self.opt_scroll.setWidgetResizable(True)
        self.opt_scroll.setMinimumHeight(48)
        self.opt_content = QWidget()
        self.opt_scroll.setWidget(self.opt_content)
        layout.addWidget(self.opt_scroll, 1)
        return page

    def _apply_style(self):
        self.setStyleSheet("""
            QWidget { font-family: 'Microsoft YaHei'; font-size: 12pt; }
            QMainWindow, QWidget#mainSettings { background: #eef2f7; }
            QFrame#banner { background: #ffffff; border: 1px solid #dde4ec; border-radius: 8px; }
            QLabel#productTitle { color: #24364b; font-size: 16pt; font-weight: bold; }
            QLabel#connectionStatus { font-size: 14pt; font-weight: bold; }
            QLabel#connectionDot { font-size: 14pt; }
            QLabel#sectionTitle { font-weight: bold; color: #174e7d; }
            QLabel#fieldHint { color: #617385; font-size: 11pt; }
            QScrollArea#mainScroll { border: none; background: #eef2f7; }
            QToolBar {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 #ffffff, stop:1 #e9eef4);
                border: none;
                border-bottom: 2px solid #4e9fd1;
                spacing: 4px;
                padding: 5px;
            }
            QToolBar QToolButton {
                padding: 6px 5px;
                border: 1px solid #c3cede;
                border-radius: 6px;
                background: #ffffff;
                font-family: 'Microsoft YaHei';
                font-size: 11pt;
                color: #2b3a4a;
            }
            QToolBar QToolButton:hover {
                background: #4e9fd1;
                border-color: #2b5876;
                color: #ffffff;
            }
            QToolBar QToolButton:pressed { background: #2b5876; color: #ffffff; }
            QToolBar QToolButton:disabled { color: #aeb8c4; background: #f3f5f8; }
            QToolBar QToolButton:checked { background: #245b8d; border-color: #245b8d; color: #ffffff; }
            QToolBar QToolButton:checked:disabled { background: #5d748c; border-color: #5d748c; }
            QToolBar::separator { background: #d0d8e3; width: 1px; margin: 4px 2px; }
            QFrame[panel="true"] {
                background: #ffffff; border-radius: 8px; border: 1px solid #dde4ec;
            }
            QLabel { border: none; background: transparent; color: #2b3a4a; }
            QLabel#programFile {
                background: #ffffff; border: 1px solid #c3cede; border-radius: 8px;
                padding: 7px 12px;
            }
            QScrollArea#optScroll { border: none; background: #ffffff; }
            QScrollArea#optScroll > QWidget > QWidget { background: #ffffff; }
            QProgressBar {
                border: 1px solid #c3cede; border-radius: 6px;
                text-align: center; height: 22px; background: #f3f5f8;
                color: #2b3a4a;
            }
            QProgressBar::chunk {
                border-radius: 5px;
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0 #43cea2, stop:1 #4e9fd1);
            }
            QPushButton {
                padding: 4px 10px; border: 1px solid #c3cede;
                border-radius: 6px; background: #ffffff; color: #2b3a4a;
            }
            QPushButton:hover { background: #e8f2fc; border-color: #2677bd; color: #174e7d; }
            QPushButton:pressed, QPushButton:checked { background: #2677bd; color: #ffffff; }
            QPushButton:disabled { color: #8593a3; background: #f3f5f8; }
            QPushButton#cloudAction, QPushButton#downloadAction { font-size: 14pt; font-weight: bold; }
            QPushButton#cloudAction:enabled { color: #174e7d; border-color: #81acd0; }
            QPushButton#downloadAction:enabled { color: #ffffff; background: #2677bd; border-color: #2677bd; }
            QPushButton#downloadAction:hover:enabled { background: #1d639e; }
            QPushButton#downloadAction:pressed:enabled { background: #174e7d; }
            QLineEdit#optPreview { font-family: Consolas; background: #f3f6fa; }
            QComboBox, QLineEdit {
                border: 1px solid #c3cede; border-radius: 5px;
                padding: 4px 8px; background: #ffffff; color: #24364b;
                selection-background-color: #2677bd; selection-color: #ffffff;
            }
            QComboBox { padding-right: 28px; }
            QComboBox:focus, QLineEdit:focus { border-color: #2677bd; }
            QComboBox:disabled, QLineEdit:disabled { color: #8593a3; background: #f3f5f8; }
            QComboBox QAbstractItemView {
                background: #ffffff; color: #24364b;
                border: 1px solid #b5c6da; padding: 4px;
                selection-background-color: #2677bd; selection-color: #ffffff;
                outline: none;
            }
            QComboBox QAbstractItemView::item {
                min-height: 28px; padding: 4px 10px;
                border: none; color: #24364b; background: #ffffff;
            }
            QComboBox QAbstractItemView::item:hover {
                background: #e8f2fc; color: #174e7d;
            }
            QComboBox QAbstractItemView::item:selected {
                background: #2677bd; color: #ffffff;
            }
            QGroupBox {
                border: 1px solid #dde4ec; border-radius: 6px;
                margin-top: 1.2em; padding-top: 0; color: #2b5876;
            }
            QGroupBox::title {
                subcontrol-origin: margin; subcontrol-position: top left;
                left: 12px; padding: 0 4px; color: #2b5876;
                background: #ffffff;
            }
            QCheckBox, QRadioButton { color: #24364b; spacing: 6px; }
            QCheckBox:disabled, QRadioButton:disabled { color: #8593a3; }
            QStatusBar { background: #e9eef4; color: #2b3a4a; }
        """)

    def _update_toolbar_state(self):
        idle = not self._closing and not self.import_in_progress and not self._usb_busy
        ready = self._can_use_usb()
        disk_mode = self._maintenance_disk is not None
        if self.btn_disk is not None:
            self.btn_disk.setText("弹出U盘" if disk_mode else "U盘")
            self.btn_disk.setToolTip("安全弹出U盘，返回烧录器主界面。" if disk_mode else "打开当前烧录器的维护U盘。")
            self.btn_disk.setEnabled(ready or (idle and disk_mode))
        self.btn_load_program.setEnabled(idle)
        if self.btn_firmware_upload is not None:
            self.btn_firmware_upload.setEnabled(idle)
        self.btn_inject_program.setEnabled(ready and self.loaded_program is not None and self.current_chip is not None)
        self.cmb_chip.setEnabled(idle)
        opt_enabled = idle and self.current_chip is not None
        self.btn_opt_page.setEnabled(opt_enabled)
        self.opt_page.setEnabled(opt_enabled)
        self.chk_channel_b.setEnabled(idle)
        self.spin_quota.setEnabled(idle)
        self.edit_image.setEnabled(idle)
        self.btn_remote_image.setEnabled(idle and not disk_mode)
        self.edit_image_desc.setEnabled(idle)
        slot = self._selected_slot()
        self.btn_inject_program.setText(f"下载到 {slot:03d} 号镜像")
        self.btn_inject_program.setToolTip(f"将已载入的程序和当前配置写入镜像 {slot:03d}，覆盖该槽。")

    def _selected_slot(self):
        return self.edit_image.value()

    def _set_import_state(self, active):
        self.import_in_progress = active
        self._update_toolbar_state()

    def _on_firmware_upload(self):
        if self.btn_firmware_upload is None or not self.btn_firmware_upload.isEnabled():
            return
        from firmware_upload_dialog import FirmwareUploadDialog

        # Upload uses only the network; the programmer connection is not touched.
        FirmwareUploadDialog(self).exec_()

    def _on_disk(self, checked=False, *, close_after=False):
        if self.btn_disk is None:
            return
        if (self._closing or self._connection_job is not None or self._usb_busy or self.import_in_progress or
                (self._maintenance_disk is None and not self._can_use_usb())):
            return
        self.statusBar().showMessage("正在安全弹出U盘…" if self._maintenance_disk else "正在验证烧录器并等待U盘…")

        def done(disk, error):
            self._maintenance_disk = disk
            if disk is not None or not self.device.is_connected():
                # Includes a lost OPEN reply or a timeout finding the authorized volume.
                # Only the same programmer's return ends the maintenance transition.
                self._maintenance_pin = True
                self._show_offline("U盘模式" if disk else "等待原烧录器重新连接…")
            if error:
                self.statusBar().showMessage(error)
                QMessageBox.warning(self, "烧录器U盘", error)
            elif disk:
                self.statusBar().showMessage(f"已打开 {disk.root}。使用完毕后请在 NX Writer 中安全弹出U盘。")
            return close_after and disk is None

        try:
            self._start_worker(MaintenanceDiskWorker(self.device, self._maintenance_disk), done)
        except Exception as exc:
            QMessageBox.warning(self, "烧录器U盘", str(exc))

    def _on_remote_image(self):
        from remote_image_dialog import RemoteImageDialog

        if self._closing or self.import_in_progress or self._usb_busy or self._maintenance_disk is not None:
            return
        slot = self._selected_slot()
        job = self._connection_job
        was_connected = (job is None or job.probe) and self._has_usb_target()
        build_image = None
        if self.loaded_program is not None and self.current_chip is not None:
            build_image = lambda: self._build_remote_image(slot)
        device_quota = None
        if was_connected and (self.loaded_program is None or build_image is not None):
            device_quota = (True, self.spin_quota.value())
        dialog = RemoteImageDialog(slot, self.device, parent=self, build_image=build_image,
                                   device_publish_quota=device_quota)
        if self.no_disk:
            dialog.transfer_status.connect(self.statusBar().showMessage)
        # Network/local work stays available, but pulls must start with a known USB target.
        dialog.set_pull_available(job is None and was_connected)
        self._remote_dialog = dialog
        self._usb_busy = True
        self._update_toolbar_state()
        try:
            dialog.exec_()
        finally:
            self._usb_busy = False
            self._remote_dialog = None
            if (was_connected or dialog.last_pull is not None) and not self.device.is_connected():
                self._show_offline("等待烧录器重新连接…")
            dialog.deleteLater()
            self._update_toolbar_state()

    def _start_worker(self, worker, callback):
        self._usb_busy = True
        self.worker = worker
        self._worker_callback = callback
        worker.finished.connect(self._worker_done, Qt.QueuedConnection)
        self._update_toolbar_state()
        try:
            worker.start()
        except Exception:
            self._usb_busy = False
            self.worker = self._worker_callback = None
            worker.deleteLater()
            self._update_toolbar_state()
            raise

    def _worker_done(self, *result):
        worker = self.worker
        callback = self._worker_callback
        worker.wait()  # The result signal is emitted just before run() returns.
        try:
            close_after = callback(*result)
        finally:
            self.worker = self._worker_callback = None
            self._usb_busy = False
            worker.deleteLater()
            self._update_toolbar_state()
        if close_after:  # Safe eject requested by closeEvent has completed.
            self.close()

    def _poll_connection(self):
        if (not self._auto_connect or self._closing or self._connection_job is not None
                or self._usb_busy or self.import_in_progress or self._maintenance_disk is not None
                or QApplication.activeModalWidget() is not None):
            return
        job = ConnectionWorker(self.device, allow_replacement=(self._allow_idle_replacement
                                                               and not self._maintenance_pin))
        self._connection_job = job
        job.finished.connect(self._connection_done)
        self._update_toolbar_state()
        try:
            job.start()
        except Exception as exc:
            self._connection_job = None
            job.deleteLater()
            self.lbl_status_text.setToolTip(str(exc))
            self._update_toolbar_state()

    def _has_usb_target(self):
        return self.device.is_connected() and self.device.identity is not None

    def _can_use_usb(self):
        return (not self._closing and self._connection_job is None and self._maintenance_disk is None
                and not self._usb_busy and not self.import_in_progress and self._has_usb_target())

    def _connection_done(self):
        job = self._connection_job
        if job is None:  # closeEvent may already have joined this worker.
            return
        job.wait()
        self._connection_job = None
        job.deleteLater()
        # A failed status request alone never releases a pin. First give the old
        # unit an entire polling interval to come back after a missed discovery.
        self._allow_idle_replacement = job.not_found and self.device.identity is not None
        if job.error:
            waiting = "等待原烧录器重新连接…" if self._maintenance_pin else "等待烧录器重新连接…"
            if self.lbl_status_text.text() != waiting:
                self._show_offline(waiting)
            self.lbl_status_text.setToolTip(job.error)
        else:
            self._maintenance_pin = False
            if not job.probe:
                self._show_connected()
        if self._remote_dialog is not None and not job.error and job.identity is not None:
            # A modal opened while discovery was in flight cannot inherit a different device.
            if self.device.identity == job.identity and self._has_usb_target():
                self._remote_dialog.set_pull_available(True)
        self._update_toolbar_state()

    def _show_connected(self):
        if self.device.identity is None:
            self._show_offline("无法确认烧录器身份")
            self.lbl_status_text.setToolTip("未读取到 USB 序列号或端口，无法安全执行设备操作。")
            return
        self.lbl_status_icon.setStyleSheet("color: #21814d;")
        self.lbl_status_text.setText("已连接")
        self.lbl_status_text.setToolTip("断电后会自动重新连接")
        self._show_detail("烧录器已连接")

    def _show_offline(self, text):
        self.lbl_status_icon.setStyleSheet("color: #a36616;")
        self.lbl_status_text.setText(text)
        self.lbl_status_text.setToolTip("")
        self._show_detail(text)

    def _show_detail(self, text):
        if not self.no_disk:
            self.statusBar().showMessage(text)

    # ── Progress ──

    @staticmethod
    def _format_size(size):
        if size < 1024:
            return f"{size} B"
        elif size < 1024 * 1024:
            return f"{size/1024:.1f} KB"
        else:
            return f"{size/1024/1024:.1f} MB"

    def _import_phase(self, text):
        self.progress.setRange(0, 0)
        self.statusBar().showMessage("进行中" if self.no_disk else text)

    def _transfer_progress(self, current, total):
        pct = current * 100 // total
        self.progress.setRange(0, 100)
        self.progress.setValue(pct)
        self.progress.setFormat(f"传输镜像文件：{self._format_size(current)} / {self._format_size(total)} ({pct}%)")

    def _sync_page_buttons(self):
        active = self.btn_opt_page if self.pages.currentWidget() is self.opt_page else self.btn_main_page
        active.setChecked(True)

    def _show_main_page(self):
        self.pages.setCurrentWidget(self.main_page)

    def _show_opt_page(self):
        if self.btn_opt_page.isEnabled():
            self.pages.setCurrentWidget(self.opt_page)

    # ── OPT Configuration ──

    def _on_reset_opt(self):
        if self.opt_page.isEnabled():
            self._build_opt_ui()
            self._show_detail("已恢复当前芯片的 OPT 默认值。")

    def _on_load_opt(self):
        if not self.opt_page.isEnabled():
            return
        file_path, _ = QFileDialog.getOpenFileName(self, "从文件中载入 OPT", "", "OPT BIN (*.bin)")
        if not file_path:
            return
        try:
            with Path(file_path).open('rb') as source:
                data = source.read(opt_bin_size(self.current_chip) + 1)
            values = decode_opt_bin(self.current_chip, data)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "OPT 载入失败", str(exc))
            return
        self._build_opt_ui(values)
        self._show_detail(f"已载入 OPT：{Path(file_path).name}")

    def _on_chip_changed(self, index):
        model = self.cmb_chip.itemData(index) or ''
        if model == self.current_model:
            return
        if self.current_chip is not None:
            self._opt_settings[self.current_model] = (self._current_opt_values(), self.chk_opt.isChecked())
        self.current_model = model
        self.current_chip = self.opt_config.get_chip(model)
        if self.current_chip is None:
            self.lbl_flash_size.setText("—")
            self.lbl_opt_model.setText("OPT 配置")
            self.chk_opt.setChecked(False)
            self._show_main_page()
            self._clear_opt_ui()
        else:
            capacity = int(self.current_chip['flash_end'], 16) - int(self.current_chip['flash_start'], 16) + 1
            self.lbl_flash_size.setText(f"{capacity:,} 字节")
            self.lbl_opt_model.setText(f"OPT 配置  ·  {self.cmb_chip.itemText(index)}")
            values, include = self._opt_settings.get(model, ({}, True))
            self.chk_opt.setChecked(include)
            self._build_opt_ui(values)
        self._update_toolbar_state()

    def _clear_opt_ui(self):
        self._opt_widgets.clear()
        self.lbl_opt_preview.clear()
        self.lbl_rdp_state.clear()
        self.opt_content = QWidget()
        self.opt_scroll.setWidget(self.opt_content)

    def _build_opt_ui(self, values=None):
        self._clear_opt_ui()
        if self.current_chip is None:
            return
        values = values or {}

        layout = QVBoxLayout(self.opt_content)
        layout.setContentsMargins(4, 4, 8, 4)
        layout.setSpacing(12)
        layout.setSizeConstraint(QLayout.SetMinimumSize)

        for w in self.current_chip.get('opt_words', []):
            grp = QGroupBox(f"{w['name']}  ({w['address']})", self.opt_content)
            grp.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
            grid = QGridLayout(grp)
            grid.setContentsMargins(12, 12, 12, 12)
            grid.setHorizontalSpacing(16)
            grid.setVerticalSpacing(10)
            grid.setColumnMinimumWidth(0, 120)
            grid.setColumnStretch(3, 1)

            # A register shares label/choice columns. Qt can remeasure all the
            # text after a font/screen change without rebuilding edited fields.
            for row, field in enumerate(w.get('fields', [])):
                name = field['name']
                label = QLabel(name, grp)
                label.setMinimumHeight(self.control_height)
                grid.addWidget(label, row, 0, Qt.AlignVCenter)
                control = self._build_field_widget(field, grp, values.get(name, field.get('default')))
                if isinstance(control, QButtonGroup):
                    for col, button in enumerate(control.buttons(), 1):
                        button.setMinimumHeight(self.control_height)
                        grid.addWidget(button, row, col, Qt.AlignLeft | Qt.AlignVCenter)
                else:
                    control.setAccessibleName(name)
                    control.setMinimumHeight(self.control_height)
                    grid.addWidget(control, row, 1, 1, 3)
                self._opt_widgets[name] = control
                self._connect_opt_signal(control)
            layout.addWidget(grp)

        layout.addStretch()
        self._update_opt_preview()

    def _connect_opt_signal(self, widget):
        """Connect widget change signals to update OPT preview."""
        if isinstance(widget, QComboBox):
            widget.currentIndexChanged.connect(self._update_opt_preview)
        elif isinstance(widget, QCheckBox):
            widget.stateChanged.connect(self._update_opt_preview)
        elif isinstance(widget, QButtonGroup):
            widget.buttonClicked.connect(self._update_opt_preview)

    def _update_opt_preview(self, *args):
        """Compute current OPT bin and show hex in preview."""
        if not self.current_chip:
            return
        try:
            buf = self._build_opt_bytes()
            hex_str = ' '.join(f'{b:02X}' for b in buf)
            self.lbl_opt_preview.setText(hex_str)

            # 直接把 RDP 结果标出来: A5 5A = 不加密, 7F 80 = 加密
            if hasattr(self, 'lbl_rdp_state'):
                rdp = (buf[0] | (buf[1] << 8)) if len(buf) >= 2 else 0xFFFF
                if rdp == 0x5AA5:
                    self.lbl_rdp_state.setText("读保护关闭")
                    self.lbl_rdp_state.setStyleSheet(
                        "color:#b03a2e; font-weight:bold; border:1px solid #e6b0aa;"
                        "border-radius:3px; background:#fdedec;")
                elif rdp == 0x807F:
                    self.lbl_rdp_state.setText("读保护开启")
                    self.lbl_rdp_state.setStyleSheet(
                        "color:#1e8449; font-weight:bold; border:1px solid #a9dfbf;"
                        "border-radius:3px; background:#eafaf1;")
                else:
                    self.lbl_rdp_state.setText("RDP 异常")
                    self.lbl_rdp_state.setStyleSheet(
                        "color:#b9770e; font-weight:bold; border:1px solid #f5cba7;"
                        "border-radius:3px; background:#fef5e7;")
        except Exception:
            pass

    def _build_field_widget(self, field, parent, selected):
        options = field.get('options', [])

        if field.get('byte'):
            combo = ScrollSafeCombo(parent)
            combo.setView(QListView())
            selected_idx = 0
            for i, opt in enumerate(options):
                combo.addItem(opt['label'], opt['value'])
                if selected == opt['value']:
                    selected_idx = i
            combo.setCurrentIndex(selected_idx)
            return combo

        if 'bit' in field:
            has_labels = any(o['label'] not in ('0', '1') for o in options)
            if has_labels:
                group = QButtonGroup(parent)
                for opt in options:
                    radio = QRadioButton(opt['label'], parent)
                    radio.setAccessibleName(f"{field['name']}：{opt['label']}")
                    group.addButton(radio, opt['value'])
                    radio.setChecked(opt['value'] == selected)
                return group
            else:
                cb = QCheckBox(parent)
                cb.setChecked(bool(selected))
                return cb

        return QLabel("", parent)

    def _get_field_value(self, field_name):
        widget = self._opt_widgets.get(field_name)
        if widget is None:
            return None
        if isinstance(widget, QComboBox):
            return widget.currentData()
        if isinstance(widget, QButtonGroup):
            return widget.checkedId() if widget.checkedButton() else None
        if isinstance(widget, QCheckBox):
            return 1 if widget.isChecked() else 0
        return None

    def _current_opt_values(self):
        return {name: value for name in self._opt_widgets if (value := self._get_field_value(name)) is not None}

    def _on_load_program(self):
        if self._usb_busy or self.import_in_progress:
            return
        file_path, _ = QFileDialog.getOpenFileName(
            self, "打开Flash文件", "", "FLASH 程序文件 (*.bin *.hex);;BIN (*.bin);;HEX (*.hex)")
        if not file_path:
            return
        try:
            loaded = LoadedProgram.from_file(file_path)
        except Exception as exc:
            QMessageBox.warning(self, "载入失败", str(exc))
            return
        self.loaded_program = loaded
        self.lbl_loaded_program.setText(f"文件名：{Path(file_path).name}")
        self.lbl_loaded_program.setToolTip(f"源文件：{file_path}")
        self.lbl_flash_used.setText(f"{len(loaded.data):,} 字节")
        self.lbl_file_checksum.setText(f"0x{sum32(loaded.data):08X}")
        self._show_main_page()
        self._update_toolbar_state()

    def _build_remote_image(self, slot):
        note, desc = _note_for_text(self.edit_image_desc.text().strip())
        return self.loaded_program.as_remote_image(
            slot, self.current_model, desc, self.chk_channel_b.isChecked(),
            True, self.spin_quota.value(),
            bytes(self._build_opt_bytes()) if self.chk_opt.isChecked() else None,
            note=note or None)

    def _on_inject_program(self):
        loaded = self.loaded_program
        if not self._can_use_usb() or loaded is None or self.current_chip is None:
            return
        slot = self._selected_slot()
        try:
            worker = LocalImageWorker(self.device, slot, self._build_remote_image(slot),
                                      loaded.display_name or loaded.name)
        except Exception as exc:
            QMessageBox.warning(self, "无法注入程序", str(exc))
            return

        self.progress.setVisible(True)
        self._import_phase("正在检查烧录器…")
        self._set_import_state(True)
        worker.progress.connect(self._transfer_progress)
        worker.log.connect(self._import_phase)
        try:
            self._start_worker(worker, self._import_done)
        except Exception as exc:
            self._import_done(False, str(exc))

    def _build_opt_bytes(self):
        return encode_opt_bin(self.current_chip, self._current_opt_values())

    def _import_done(self, ok, msg):
        self.progress.setVisible(False)
        if self.no_disk:
            self.statusBar().showMessage("完成" if ok else "失败")
        else:
            timings = self.worker.timings if self.worker is not None else {}
            self.progress.setToolTip("\n".join(f"{phase}：{seconds:.2f} 秒" for phase, seconds in timings.items()))
            self.statusBar().setToolTip(self.progress.toolTip())
        if ok:
            ready = (f"加密镜像 {self.worker.slot:03d} 已写入并设为当前镜像。"
                     f"耗时 {self.worker.elapsed:.1f} 秒。")
            self._show_detail(ready + msg)
            if msg:
                QMessageBox.warning(self, "注入完成，清理未完成", ready + "\n" + msg)
            else:
                QMessageBox.information(self, "注入完成", ready + "\n"
                                        "自动模式检测到芯片后开始烧录；手动模式按中键开始。\n"
                                        "本次烧录次数设置已写入烧录器。")
        else:
            self._show_detail(f"注入失败: {msg}")
            QMessageBox.warning(self, "注入失败", msg)
        self._set_import_state(False)

    # ── Close ──

    def closeEvent(self, event):
        if self._usb_busy or self.import_in_progress or QApplication.activeModalWidget() is not None:
            self.statusBar().showMessage("请等待当前操作完成后关闭窗口。")
            event.ignore()
            return
        if self._maintenance_disk is not None:
            event.ignore()
            self._on_disk(close_after=True)
            return
        if not self._closing:
            self._closing = True
            self._startup_connection_timer.stop()
            self._connection_timer.stop()
            job, self._connection_job = self._connection_job, None
            if job is not None:
                job.requestInterruption()
                job.wait()
                job.deleteLater()
            self.device.disconnect()
        event.accept()


# ─── Entry Point ───────────────────────────────────────────────────────────────

def main():
    configure_high_dpi()
    app = QApplication(sys.argv)
    app.setApplicationName("NX Writer")
    app.setStyle("Fusion")

    window = DAPLinkManager()
    window.show()

    sys.exit(app.exec_())


if __name__ == '__main__':
    main()
