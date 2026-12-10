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
import tempfile
from hashlib import sha256
from pathlib import Path

from desktop_qt import _fix_qt_plugin_path
_fix_qt_plugin_path()

import usb.core
import usb.util

from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QToolBar, QAction, QActionGroup, QPushButton, QLabel, QProgressBar, QFileDialog,
    QMessageBox, QFrame,
    QLineEdit, QComboBox, QScrollArea, QGroupBox, QRadioButton,
    QButtonGroup, QCheckBox, QGridLayout, QListView, QLayout, QSizePolicy, QSpinBox,
    QStackedWidget, QStyle, QStyleOptionButton, QStyleOptionFocusRect,
)
from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal, QSize, QRectF
from PyQt5.QtGui import QIcon, QFont, QPixmap, QPainter, QColor

from opt_config import OptConfig, CHIP_DISPLAY_NAMES, decode_opt_bin, encode_opt_bin, opt_bin_size
from local_program import LoadedProgram
import publisher_disk
from image_tool import (
    CMD_IMAGE_INFO, CMD_IMAGE_COMMIT, CMD_IMAGE_ABORT, CMD_QUOTA_PEEK,
    CMD_GET_FREE, CMD_IMAGE_GET_RECORD, IMAGE_TIMEOUT, IMAGE_RECORD_SIZE,
    IMAGE_SLOTS, IMAGE_FW_MAX, IMAGE_ID_NONE, IMAGE_CAP_DISPLAY_NAME, ImageCommitError, ImageTarget,
    display_program_name, unique_firmware_name, opt_name_for, sum32,
)

from probe_device import (
    DAPLinkDevice,
    VID, PID, CUSTOMBULK_INTERFACE, EP_OUT, EP_IN,
    PACKET_SIZE, MAX_DATA, TIMEOUT, BURN_QUOTA_MAX, PREPARE_TIMEOUT,
    CMD_LIST_DIR, CMD_OPEN_WRITE, CMD_WRITE_DATA, CMD_CLOSE_FILE, CMD_OPEN_READ,
    CMD_READ_DATA, CMD_DELETE_FILE, CMD_MKDIR, CMD_GET_STATUS, CMD_RENAME,
    CMD_STAGE_ALGORITHM, CMD_PREPARE_DOWNLOAD, CMD_GET_BURN_QUOTA, CMD_SET_BURN_QUOTA, STATUS_OK,
    STATUS_ERR, STATUS_BUSY, STATUS_EOF,
)

# ─── Worker Threads ─────────────────────────────────────────────────────────────

class ConnectionWorker(QThread):
    def __init__(self, device):
        super().__init__()
        self.device = device
        self.probed_handle = device.dev
        self.probe = device.is_connected()
        self.error = ''

    def run(self):
        try:
            if self.probe:
                self.device.check_status()
            else:
                self.device.connect()
        except Exception as exc:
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


class ImportWorker(QThread):
    """上传程序与可选OPT，重新加载本次次数设置后提交离线烧录准备。"""
    progress = pyqtSignal(str, int, int)  # step_name, current, total
    log = pyqtSignal(str)
    finished = pyqtSignal(bool, str)

    def __init__(self, device, program_path, algorithm_name, opt_path=None, quota_setting=None, channel_b=False,
                 image_target=None, *, program_name=None, note_data=None, display_name=None):
        super().__init__()
        self.image_target = image_target
        self.note_data = note_data
        self.device = device
        self.program_path = program_path
        self.display_name = display_name
        self.program_name = program_name or os.path.basename(program_path)
        if display_name and not display_name.isascii():
            # Distinct Chinese basenames must not share the sanitized fallback
            # filename (and thus the same OPT file and quota record).
            self.program_name = self._display_alias(display_name)
        if image_target is None and opt_path is not None:
            self.program_name = self._ordinary_opt_program_name(self.program_name)
        if image_target is None and display_name and len(self.program_name) > 31:
            self.program_name = self._display_alias(display_name)
        self.algorithm_name = algorithm_name
        self.opt_path = opt_path
        self.channel_b = bool(channel_b)
        self.checksum = None  # 只保留设备确认的校验值。
        # 主界面传入本次导入的次数快照，后台线程不读取控件；None兼容旧的独立调用。
        self.quota_setting = tuple(quota_setting) if quota_setting is not None else None
        self.quota_result = None  # 只保存设备确认成功的次数，供上位机显示实际已写入的值。
        self.quota_error = ""  # 区分次数加载失败与程序上传失败，避免错误提示误导用户。

    @staticmethod
    def _ordinary_opt_program_name(name):
        # PREPARE stops at the first dot, while the runtime uses the last.
        # FF_MAX_LFN=32 leaves 24 characters before "_opt.bin".
        stem = os.path.splitext(name)[0]
        if "." not in stem and len(stem) <= 24 and not stem.lower().endswith("_opt"):
            return name
        # FatFs treats case variants as the same file. Keep distinct revisions
        # and long stems from collapsing to the same name when shortening them.
        digest = sha256(name.lower().encode("utf-8")).hexdigest()[:10]
        prefix = stem.replace(".", "_")[:13].strip(" _-") or "fw"
        return f"{prefix}_{digest}.bin"

    @staticmethod
    def _display_alias(name):
        digest = sha256(name.casefold().encode("utf-8")).hexdigest()[:16]
        return f"fw_{digest}.bin"

    def _sync_display_file(self, directory, basename, data, label):
        """Update display metadata before STAGE_IMAGE locks writes to the BIN directory."""
        path = directory + basename
        if data:
            try:
                self.device.mkdir(directory)
            except Exception:
                pass
            self.log.emit(f"正在上传{label}")
            if self.device.push_bytes(path, data) != len(data):
                raise RuntimeError(f"{label}上传不完整")
        elif self.device.file_size(path) is not None:
            self.device.rm(path)

    # 后台导入固件、算法和可选OPT文件，确认准备完成后设备转入离线烧录。
    def run(self):
        self.checksum = None  # 每次导入开始清除此前结果，失败不能沿用旧校验值。
        self.quota_result = None
        self.quota_error = ""
        session_started = False
        try:
            # Reopening is safe here, never after a file or quota write has started.
            prog_name = self.program_name
            if self.image_target is not None:
                if not 0 < os.path.getsize(self.program_path) <= IMAGE_FW_MAX:
                    raise ValueError(f"镜像固件不能为空，且不能超过 {IMAGE_FW_MAX // 1024} KB。")
                prog_name = unique_firmware_name(self.image_target.slot, base_hint=prog_name)
            # SUM32 binds the display metadata to the same payload verified by PREPARE.
            expected_checksum = 0
            with open(self.program_path, 'rb') as program_file:
                for chunk in iter(lambda: program_file.read(65536), b''):
                    expected_checksum = (expected_checksum + sum(chunk)) & 0xFFFFFFFF
            name_data = b""
            if self.display_name is not None:
                from note_font import NAME_DIR, build_filename
                fallback = (display_program_name(self.image_target.slot, prog_name)
                            if self.image_target is not None else prog_name)
                if self.display_name != fallback:
                    name_data = build_filename(self.display_name, expected_checksum)
            self.device.ensure_connection()
            self.device.get_burn_quota()
            if self.display_name is not None:
                self._sync_display_file(NAME_DIR, prog_name, name_data, "固件文件名")
            if self.image_target is not None:
                self._sync_display_file("0:/download/note/", f"{self.image_target.slot:03d}.bin",
                                        self.note_data, "烧录说明")
                self._stage()
                session_started = True
            try:
                self.device.mkdir("0:/download/bin/")
            except Exception:
                pass

            if self.image_target is None:
                session_started = True
                self._stage()
            self.log.emit("Uploading program: " + prog_name)
            written = self.device.push(
                self.program_path,
                "0:/download/bin/" + prog_name,
                self._cb)
            if written != os.path.getsize(self.program_path):
                raise RuntimeError(f"Program upload incomplete: {written} bytes")

            opt_required = self.opt_path is not None
            if opt_required:
                opt_name = opt_name_for(prog_name)
                self.log.emit("Uploading OPT: " + opt_name)
                written = self.device.push(
                    self.opt_path,
                    "0:/download/bin/" + opt_name,
                    self._cb)
                if written != os.path.getsize(self.opt_path):
                    raise RuntimeError(f"OPT upload incomplete: {written} bytes")

            self.log.emit("正在确认烧录准备")
            self._stage()
            if self.quota_setting is not None:
                # 暂存算法仍锁住自动烧录；必须先成功写入次数，再发0x0C最终提交指令。
                # 用最终上传的主BIN文件名指定次数，暂存期间设备当前选择已清空。
                self.log.emit("正在重新加载该固件烧录次数：" + prog_name)
                try:
                    self.quota_result = self.device.set_burn_quota(*self.quota_setting, program_name=prog_name)
                except Exception as exc:
                    self.quota_error = str(exc)
                    raise RuntimeError("烧录次数重新加载失败：" + str(exc)) from exc
                remaining_text = f"{self.quota_result['remaining']:03d}次" if self.quota_result['enabled'] else "不限"
                self.log.emit("该固件烧录次数已重新加载：" + remaining_text)
            self.checksum = self.device.prepare_download(
                prog_name, opt_required, checksum=expected_checksum,
                channel_b=self.channel_b, image=self.image_target is not None)
            self.log.emit(f"Checksum(SUM32): {self.checksum:08X}")  # 已由设备确认，按8位大写十六进制显示。
            self.finished.emit(True, "Device ready for offline programming")
        except Exception as e:
            # 导入失败取消暂存，恢复设备待机；断线时取消失败交由设备断线清理。
            if session_started:
                try:
                    self.device.stage_algorithm("")
                except Exception:
                    pass
            self.finished.emit(False, str(e))

    def _stage(self):
        if self.image_target is None:
            self.device.stage_algorithm(self.algorithm_name)
        else:
            self.device.stage_image(self.image_target, self.algorithm_name)

    def _cb(self, cur, total):
        self.progress.emit("", cur, total)


# ─── Main Window ───────────────────────────────────────────────────────────────

class ScrollSafeCombo(QComboBox):
    def wheelEvent(self, event):
        event.ignore()  # 留给外层滚动区；滚轮不提交配置变更。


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


class DAPLinkManager(QMainWindow):
    def __init__(self):
        super().__init__()
        self.device = DAPLinkDevice()
        self.worker = None

        # OPT configuration
        self.opt_config = OptConfig()
        self.current_chip = None
        self.current_model = ''
        self.loaded_program = None
        self.import_in_progress = False
        self._watch_connection = False
        self._connection_job = None
        self._remote_dialog = None
        self._maintenance_disk = None
        self._usb_busy = False
        self._opt_widgets = {}
        self._opt_settings = {}  # 按芯片保留本次运行的字段和包含开关，不写入磁盘。
        self._connection_timer = QTimer(self)
        self._connection_timer.setInterval(2000)
        self._connection_timer.timeout.connect(self._poll_connection)

        self.setWindowTitle("NX Writer")
        self.setFont(QFont("Microsoft YaHei", 12))
        self.control_height = max(36, self.fontMetrics().height() + 14)
        self.setMinimumSize(900, 600)
        self.resize(1000, 760)

        self._init_ui()
        self._apply_style()
        self._update_toolbar_state()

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
        self.statusBar().showMessage("就绪")

    def _build_toolbar(self):
        self.toolbar = QToolBar("主工具栏")
        self.toolbar.setIconSize(QSize(20, 20))
        self.toolbar.setMovable(False)

        self.btn_connect = QAction("🔌 连接", self)
        self.btn_connect.triggered.connect(self._on_connect)
        self.toolbar.addAction(self.btn_connect)

        self.btn_disconnect = QAction("⏏ 断开", self)
        self.btn_disconnect.triggered.connect(self._on_disconnect)
        self.toolbar.addAction(self.btn_disconnect)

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
        dpr = self.devicePixelRatioF()
        logo = logo.scaledToHeight(round(44 * dpr), Qt.SmoothTransformation)
        logo.setDevicePixelRatio(dpr)
        brand = QLabel()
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
        self.main_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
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
        chip_bar.setColumnStretch(1, 1)
        # 芯片显示别名和内部配置键分开，切换型号本身不访问设备。
        chip_bar.addWidget(QLabel("芯片型号："), 0, 0)
        self.cmb_chip = ScrollSafeCombo()
        self.cmb_chip.setView(QListView())
        self.cmb_chip.setMinimumWidth(220)
        self.cmb_chip.setMinimumHeight(self.control_height)
        self.cmb_chip.addItem("请选择芯片")
        for model in self.opt_config.get_chip_models():
            self.cmb_chip.addItem(CHIP_DISPLAY_NAMES.get(model, model), model)
        self.cmb_chip.currentIndexChanged.connect(self._on_chip_changed)
        chip_bar.addWidget(self.cmb_chip, 0, 1)

        self.chk_channel_b = QCheckBox("启用通道 B（双通道烧录）")
        self.chk_channel_b.setToolTip("不勾选时仅使用通道 A；勾选后两路可独立烧录。")
        chip_bar.addWidget(QLabel("烧录通道："), 1, 0)
        chip_bar.addWidget(self.chk_channel_b, 1, 1)

        chip_bar.addWidget(QLabel("烧录次数："), 2, 0)
        quota_row = QHBoxLayout()
        quota_row.setSpacing(10)
        self.chk_quota = QCheckBox("启用次数限制")
        self.spin_quota = QSpinBox()
        self.spin_quota.setRange(0, BURN_QUOTA_MAX)
        self.spin_quota.setValue(100)
        self.spin_quota.setSuffix(" 次")
        self.spin_quota.setToolTip("设备烧录次数随注入或发布的程序保存。0 次表示额度已用尽，不勾选表示不限。")
        self.spin_quota.setMinimumWidth(110)
        self.chk_quota.toggled.connect(self._update_toolbar_state)
        quota_row.addWidget(self.chk_quota)
        quota_row.addWidget(self.spin_quota)
        quota_row.addStretch()
        chip_bar.addLayout(quota_row, 2, 1)

        chip_bar.addWidget(QLabel("镜像号："), 3, 0)
        image_row = QHBoxLayout()
        image_row.setSpacing(10)
        self.cmb_image = ScrollSafeCombo()
        self.cmb_image.setView(QListView())
        self.cmb_image.setAccessibleName("镜像号")
        self.cmb_image.setMinimumWidth(100)
        for slot in range(IMAGE_SLOTS):
            self.cmb_image.addItem(f"{slot:03d}", slot)
        self.cmb_image.setToolTip("默认 000。下载或从云端拉取会覆盖所选槽并切换到该镜像。")
        self.cmb_image.currentIndexChanged.connect(self._update_toolbar_state)
        image_row.addWidget(self.cmb_image)
        hint = QLabel("下载会覆盖所选镜像号")
        hint.setObjectName("fieldHint")
        image_row.addWidget(hint)
        image_row.addStretch()
        chip_bar.addLayout(image_row, 3, 1)

        chip_bar.addWidget(QLabel("烧录说明："), 4, 0)
        self.edit_image_desc = QLineEdit()
        self.edit_image_desc.setAccessibleName("烧录说明")
        self.edit_image_desc.setMaxLength(33)
        self.edit_image_desc.setPlaceholderText("选填，中文说明（≤16 个汉字或等宽字符）")
        self.edit_image_desc.setToolTip("写入烧录器主界面的说明行；每条镜像最多 16 个不同汉字，"
                                        "镜像表里保存 ASCII 简写。")
        chip_bar.addWidget(self.edit_image_desc, 4, 1)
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
        self.lbl_rdp_state.setMinimumWidth(self.fontMetrics().horizontalAdvance("读保护已开启") + 16)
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
        idle = not self.import_in_progress and not self._usb_busy
        ready = self._can_use_usb()
        self.btn_connect.setEnabled(not self._watch_connection and self._connection_job is None and idle)
        disk_mode = self._maintenance_disk is not None
        self.btn_disconnect.setEnabled(self._watch_connection and idle and not disk_mode)
        self.btn_disk.setText("弹出U盘" if disk_mode else "U盘")
        self.btn_disk.setToolTip("安全弹出U盘，返回烧录器主界面。" if disk_mode else "打开当前烧录器的维护U盘。")
        self.btn_disk.setEnabled(idle and self._connection_job is None and (disk_mode or ready))
        self.btn_load_program.setEnabled(idle)
        self.btn_inject_program.setEnabled(ready and self.loaded_program is not None and self.current_chip is not None)
        self.cmb_chip.setEnabled(idle)
        opt_enabled = idle and self.current_chip is not None
        self.btn_opt_page.setEnabled(opt_enabled)
        self.opt_page.setEnabled(opt_enabled)
        self.chk_channel_b.setEnabled(idle)
        self.chk_quota.setEnabled(idle)
        self.spin_quota.setEnabled(idle and self.chk_quota.isChecked())
        self.cmb_image.setEnabled(idle)
        self.btn_remote_image.setEnabled(idle and not disk_mode)
        self.edit_image_desc.setEnabled(idle)
        slot = self._selected_slot()
        self.btn_inject_program.setText(f"下载到 {slot:03d} 号镜像")
        self.btn_inject_program.setToolTip(f"将已载入的程序和当前配置写入镜像 {slot:03d}，覆盖该槽。")

    def _selected_slot(self):
        slot = self.cmb_image.currentData()
        return 0 if slot is None else slot

    def _set_import_state(self, active):
        self.import_in_progress = active
        self._update_toolbar_state()

    def _on_firmware_upload(self):
        from firmware_upload_dialog import FirmwareUploadDialog

        # Upload uses only the network; the programmer connection is not touched.
        FirmwareUploadDialog(self).exec_()

    def _on_disk(self, checked=False, *, close_after=False):
        if (self._connection_job is not None or self._usb_busy or self.import_in_progress or
                (self._maintenance_disk is None and not self._can_use_usb())):
            return
        self.statusBar().showMessage("正在安全弹出U盘…" if self._maintenance_disk else "正在验证烧录器并等待U盘…")

        def done(disk, error):
            self._maintenance_disk = disk
            if not self.device.is_connected():
                self._show_offline("U盘模式" if disk else "等待烧录器重新连接…")
            self._update_toolbar_state()
            if error:
                self.statusBar().showMessage(error)
                QMessageBox.warning(self, "烧录器U盘", error)
            elif disk:
                self.statusBar().showMessage(f"已打开 {disk.root}。使用完毕后请安全弹出U盘。")
            if close_after and disk is None:
                self.close()

        self._start_worker(MaintenanceDiskWorker(self.device, self._maintenance_disk), done)

    def _on_remote_image(self):
        from remote_image_dialog import RemoteImageDialog

        if self.import_in_progress or self._usb_busy or self._maintenance_disk is not None:
            return
        slot = self._selected_slot()
        was_connected = self.device.is_connected()
        job = self._connection_job
        build_image = None
        if self.loaded_program is not None and self.current_chip is not None:
            build_image = lambda: self._build_remote_image(slot)
        device_quota = None
        if was_connected and (self.loaded_program is None or build_image is not None):
            device_quota = (self.chk_quota.isChecked(), self.spin_quota.value())
        dialog = RemoteImageDialog(slot, self.device, parent=self, build_image=build_image,
                                   device_publish_quota=device_quota)
        if job is not None:
            dialog.set_pull_available(False)
        self._remote_dialog = dialog
        self._usb_busy = True
        self._update_toolbar_state()
        try:
            dialog.exec_()
        finally:
            self._usb_busy = False
            self._remote_dialog = None
            if dialog.last_pull is not None:
                if not self._watch_connection:
                    self.device.disconnect()
                    self.device.identity = None
                elif not self.device.is_connected():
                    self._show_offline("等待烧录器重新连接…")
                else:
                    self._show_connected()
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
        self._worker_callback = None
        worker.wait()  # The result signal is emitted just before run() returns.
        self._usb_busy = False
        self._update_toolbar_state()
        callback(*result)
        if self.worker is worker:
            self.worker = None
        worker.deleteLater()

    def _poll_connection(self):
        if (not self._watch_connection or self._connection_job is not None or self._usb_busy
                or self.import_in_progress or QApplication.activeModalWidget() is not None):
            return
        self._connection_job = ConnectionWorker(self.device)
        self._connection_job.finished.connect(self._connection_done)
        self._update_toolbar_state()
        self._connection_job.start()

    def _can_use_usb(self):
        return (self._watch_connection and self._maintenance_disk is None and self.device.is_connected()
                and (self._connection_job is None or self._connection_job.probe)
                and not self._usb_busy and not self.import_in_progress)

    def _on_connect(self):
        self._watch_connection = True
        self._connection_timer.start()
        self.statusBar().showMessage("正在连接烧录器…")
        self._poll_connection()

    def _connection_done(self):
        job = self._connection_job
        self._connection_job = None
        job.deleteLater()
        if not self._watch_connection:
            self.device.disconnect()
            self.device.identity = None
        elif job.error:
            # A click can start an operation after its idle probe has been sent.
            if (self._remote_dialog is None and job.probe
                    and ((self.device.is_connected() and self.device.dev is not job.probed_handle)
                         or self._usb_busy or self.import_in_progress or QApplication.activeModalWidget() is not None)):
                self._update_toolbar_state()
                return
            self.device.disconnect()
            if self._maintenance_disk is None:
                self._show_offline("等待烧录器重新连接…")
                self.lbl_status_text.setToolTip(job.error)
        elif not job.probe:
            self._maintenance_disk = None  # Also handles safe eject from Windows Explorer.
            self._show_connected()
        if self._remote_dialog is not None:
            self._remote_dialog.set_pull_available(True)
        self._update_toolbar_state()

    def _show_connected(self):
        self.lbl_status_icon.setStyleSheet("color: #21814d;")
        self.lbl_status_text.setText("已连接")
        self.lbl_status_text.setToolTip("断电后会自动重新连接")
        self.statusBar().showMessage("烧录器已连接")

    def _show_offline(self, text):
        self.lbl_status_icon.setStyleSheet("color: #a36616;")
        self.lbl_status_text.setText(text)
        self.lbl_status_text.setToolTip("")
        self.statusBar().showMessage(text)

    def _on_disconnect(self):
        self._watch_connection = False
        self._connection_timer.stop()
        if self._connection_job is None:
            self.device.disconnect()
            self.device.identity = None
        self._show_offline("已断开")
        self._update_toolbar_state()

    # ── Progress ──

    @staticmethod
    def _format_size(size):
        if size < 1024:
            return f"{size} B"
        elif size < 1024 * 1024:
            return f"{size/1024:.1f} KB"
        else:
            return f"{size/1024/1024:.1f} MB"

    def _transfer_progress(self, current, total):
        if total > 0:
            pct = current * 100 // total
            self.progress.setValue(pct)
            self.progress.setFormat(f"{self._format_size(current)} / {self._format_size(total)} ({pct}%)")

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
            self.statusBar().showMessage("已恢复当前芯片的 OPT 默认值。")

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
        self.statusBar().showMessage(f"已载入 OPT：{Path(file_path).name}")

    @staticmethod
    def _valid_name(name, require_bin=False):
        try:
            encoded = name.encode('ascii')
        except UnicodeEncodeError:
            return False
        if not 1 <= len(encoded) <= 31:
            return False
        if name in ('.', '..') or any(c in name for c in '/\\:'):
            return False
        return not require_bin or name.lower().endswith('.bin')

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

        words = self.current_chip.get('opt_words', [])
        label_width = max([120] + [
            self.fontMetrics().horizontalAdvance(field['name']) + 12
            for word in words for field in word.get('fields', [])
        ])
        for w in words:
            grp = QGroupBox(f"{w['name']}  ({w['address']})", self.opt_content)
            grp.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
            grp_layout = QGridLayout(grp)
            grp_layout.setContentsMargins(12, 12, 12, 12)
            grp_layout.setHorizontalSpacing(16)
            grp_layout.setVerticalSpacing(10)
            grp_layout.setColumnStretch(1, 1)

            radio_rows = []
            for row, field in enumerate(w.get('fields', [])):
                value = values.get(field['name'], field.get('default'))
                widget = self._build_field_widget(field, grp, value)
                widget.setAccessibleName(field['name'])
                if hasattr(widget, '_btn_group'):
                    radio_rows.append(widget._btn_group.buttons())
                widget.setMinimumHeight(self.control_height)
                label = QLabel(field['name'], grp)
                label.setFixedWidth(label_width)
                label.setMinimumHeight(self.control_height)
                grp_layout.addWidget(label, row, 0, Qt.AlignVCenter)
                grp_layout.addWidget(widget, row, 1)
                self._opt_widgets[field['name']] = widget
                # Connect change signals for live preview
                self._connect_opt_signal(widget)

            # Match the widest first choice in the group, not the text in each row.
            if radio_rows:
                for column in zip(*radio_rows):
                    width = max(button.sizeHint().width() for button in column)
                    for button in column:
                        button.setFixedWidth(width)
            layout.addWidget(grp)

        layout.addStretch()
        self._update_opt_preview()

    def _connect_opt_signal(self, widget):
        """Connect widget change signals to update OPT preview."""
        if isinstance(widget, QComboBox):
            widget.currentIndexChanged.connect(self._update_opt_preview)
        elif isinstance(widget, QCheckBox):
            widget.stateChanged.connect(self._update_opt_preview)
        elif isinstance(widget, QWidget) and hasattr(widget, '_btn_group'):
            widget._btn_group.buttonClicked.connect(self._update_opt_preview)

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
            combo.setFixedHeight(self.control_height)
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
                # Wrap radio buttons in a container widget for proper parent chain
                container = QWidget(parent)
                hbox = QHBoxLayout(container)
                hbox.setContentsMargins(0, 0, 0, 0)
                hbox.setSpacing(20)
                group = QButtonGroup(container)
                for opt in options:
                    radio = QRadioButton(opt['label'], container)
                    group.addButton(radio, opt['value'])
                    hbox.addWidget(radio)
                    radio.setChecked(opt['value'] == selected)
                hbox.addStretch()
                container._btn_group = group
                return container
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
        if hasattr(widget, '_btn_group'):
            btn = widget._btn_group.checkedButton()
            if btn:
                return widget._btn_group.id(btn)
            return None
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
            self.chk_quota.isChecked(), self.spin_quota.value(),
            bytes(self._build_opt_bytes()) if self.chk_opt.isChecked() else None,
            note=note or None)

    def _on_inject_program(self):
        loaded = self.loaded_program
        if not self._can_use_usb() or loaded is None or self.current_chip is None:
            return
        algorithm_name = self.opt_config.get_algorithm(self.current_model)
        slot = self._selected_slot()
        scratch = None
        try:
            if not self._valid_name(algorithm_name, require_bin=True):
                raise ValueError("所选芯片的算法配置无效。")
            if not 0 < len(loaded.data) <= IMAGE_FW_MAX:
                raise ValueError(f"镜像程序应为 1–{IMAGE_FW_MAX} 字节。")
            note_data, record_desc = _note_for_text(self.edit_image_desc.text().strip())
            image_target = ImageTarget(slot, self.current_model, record_desc)
            image_target.stage_request(algorithm_name)
            scratch = tempfile.TemporaryDirectory(prefix="nx-writer-", ignore_cleanup_errors=True)
            # The device filename is independent of the private temporary path.
            program_path = Path(scratch.name) / "program.bin"
            program_path.write_bytes(loaded.data)
            opt_path = None
            if self.chk_opt.isChecked():
                opt_path = Path(scratch.name) / "options.bin"
                opt_path.write_bytes(self._build_opt_bytes())
            worker = ImportWorker(self.device, program_path, algorithm_name, opt_path,
                                  quota_setting=(self.chk_quota.isChecked(), self.spin_quota.value()),
                                  channel_b=self.chk_channel_b.isChecked(), image_target=image_target,
                                  program_name=loaded.name, note_data=note_data,
                                  display_name=loaded.display_name or loaded.name)
        except Exception as exc:
            if scratch is not None:
                scratch.cleanup()
            QMessageBox.warning(self, "无法注入程序", str(exc))
            return

        def finished(ok, message):
            scratch.cleanup()  # _worker_done 已等待本次线程退出。
            self._import_done(ok, message)

        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.statusBar().showMessage("正在注入烧录器…")
        self._set_import_state(True)
        worker.progress.connect(lambda step, cur, total: self._transfer_progress(cur, total))
        worker.log.connect(lambda msg: self.statusBar().showMessage(msg))
        try:
            self._start_worker(worker, finished)
        except Exception as exc:
            finished(False, str(exc))

    def _build_opt_bytes(self):
        return encode_opt_bin(self.current_chip, self._current_opt_values())

    def _import_done(self, ok, msg):
        self.progress.setVisible(False)
        quota_result = getattr(self.worker, 'quota_result', None)
        if ok:
            ready = f"镜像 {self.worker.image_target.slot:03d} 已写入并设为当前镜像。"
            self.statusBar().showMessage(ready + ("烧录次数已重新加载。" if quota_result is not None else ""))
            QMessageBox.information(self, "注入完成", ready + "\n"
                                    "自动模式检测到芯片后开始烧录；手动模式按中键开始。\n"
                                    "本次烧录次数设置已写入烧录器。")
        else:
            self.statusBar().showMessage(f"注入失败: {msg}")
            QMessageBox.warning(self, "注入失败", msg)
        self._set_import_state(False)

    # ── Close ──

    def closeEvent(self, event):
        if self._usb_busy or self.import_in_progress:
            self.statusBar().showMessage("请等待设备操作完成后关闭窗口。")
            event.ignore()
            return
        if self._maintenance_disk is not None:
            event.ignore()
            if self._connection_job is not None:
                QTimer.singleShot(100, self.close)  # finished may already be queued.
            else:
                self._on_disk(close_after=True)
            return
        self._connection_timer.stop()
        self._watch_connection = False
        if self._connection_job is not None:
            self._connection_job.wait()
        self.device.disconnect()
        event.accept()


# ─── Entry Point ───────────────────────────────────────────────────────────────

def main():
    app = QApplication(sys.argv)
    app.setApplicationName("NX Writer")
    app.setStyle("Fusion")

    window = DAPLinkManager()
    window.show()

    sys.exit(app.exec_())


if __name__ == '__main__':
    main()
