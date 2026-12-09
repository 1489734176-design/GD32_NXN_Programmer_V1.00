# 固件次数独立保存到设备；重新导入只加载当前导入文件的次数，不影响其他固件。
#!/usr/bin/env python3
"""
NX Writer
PyQt5 GUI for transferring files to/from GD32 DAPLINK device.

Usage:
    python daplink_manager.py

Requires: PyQt5, pyusb, libusb-package
    pip install PyQt5 pyusb libusb-package
"""

import sys
import os
import struct
import tempfile
from hashlib import sha256
from pathlib import Path

from desktop_qt import _fix_qt_plugin_path
_fix_qt_plugin_path()

import usb.core
import usb.util

from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QSplitter, QTreeWidget, QTreeWidgetItem, QToolBar, QAction,
    QPushButton, QLabel, QProgressBar, QStatusBar, QFileDialog,
    QMessageBox, QInputDialog, QHeaderView, QFrame, QStyle,
    QLineEdit, QComboBox, QScrollArea, QGroupBox, QRadioButton,
    QButtonGroup, QCheckBox, QGridLayout, QListView, QLayout, QSizePolicy, QSpinBox
)
from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal, QSize
from PyQt5.QtGui import QIcon, QFont, QColor, QPixmap

from opt_config import OptConfig, CHIP_DISPLAY_NAMES
from local_program import LoadedProgram
import publisher_disk
from image_tool import (
    CMD_IMAGE_INFO, CMD_IMAGE_COMMIT, CMD_IMAGE_ABORT, CMD_QUOTA_PEEK,
    CMD_GET_FREE, CMD_IMAGE_GET_RECORD, IMAGE_TIMEOUT, IMAGE_RECORD_SIZE,
    IMAGE_SLOTS, IMAGE_FW_MAX, IMAGE_ID_NONE, IMAGE_CAP_DISPLAY_NAME, ImageCommitError, ImageTarget,
    display_program_name, unique_firmware_name, opt_name_for,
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


class ListDirWorker(QThread):
    finished = pyqtSignal(list, str)  # entries, error
    def __init__(self, device, path):
        super().__init__()
        self.device = device
        self.path = path

    def run(self):
        try:
            entries = self.device.list_dir(self.path)
            self.finished.emit(entries, "")
        except Exception as e:
            self.finished.emit([], str(e))


class TransferWorker(QThread):
    progress = pyqtSignal(int, int)  # current, total
    finished = pyqtSignal(int, str)  # bytes, error
    def __init__(self, device, mode, src, dst):
        super().__init__()
        self.device = device
        self.mode = mode  # 'push' or 'pull'
        self.src = src
        self.dst = dst
    # 后台上传/下载文件并报告进度，完成后返回传输字节数。
    def run(self):
        try:
            def cb(cur, total):
                self.progress.emit(cur, total)
            if self.mode == 'push':
                n = self.device.push(self.src, self.dst, cb)
            else:
                n = self.device.pull(self.src, self.dst, cb)
            self.finished.emit(n, "")
        except Exception as e:
            self.finished.emit(0, str(e))


class ActionWorker(QThread):
    finished = pyqtSignal(bool, str)
    def __init__(self, device, action, path, path2=None):
        super().__init__()
        self.device = device
        self.action = action
        self.path = path
        self.path2 = path2
    # 后台执行设备目录创建或文件删除操作。
    def run(self):
        try:
            if self.action == 'mkdir':
                self.device.mkdir(self.path)
            elif self.action == 'rm':
                self.device.rm(self.path)
            self.finished.emit(True, "")
        except Exception as e:
            self.finished.emit(False, str(e))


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
        self.checksum = None  # 只在设备确认主BIN的SUM32后保留值，供GUI显示。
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


class DAPLinkManager(QMainWindow):
    def __init__(self):
        super().__init__()
        self.device = DAPLinkDevice()
        self.current_remote_path = "/"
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
        self._upload_queue = []
        self._opt_widgets = {}
        self._connection_timer = QTimer(self)
        self._connection_timer.setInterval(2000)
        self._connection_timer.timeout.connect(self._poll_connection)

        self.setWindowTitle("NX Writer")
        self.setFont(QFont("Microsoft YaHei", 10))
        self.control_height = max(36, self.fontMetrics().height() + 16)
        self.setMinimumSize(900, 600)
        self.resize(1000, 760)

        self._init_ui()
        self._apply_style()
        self._update_toolbar_state()

    def _init_ui(self):
        # ── Toolbar ──
        self.toolbar = QToolBar("Main Toolbar")
        self.toolbar.setIconSize(QSize(20, 20))
        self.toolbar.setMovable(False)
        self.addToolBar(self.toolbar)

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

        self.btn_load_program = QAction("从文件载入", self)
        self.btn_load_program.setToolTip("选择 BIN 或 HEX，将程序保存在上位机内存中。")
        self.btn_load_program.triggered.connect(self._on_load_program)
        self.toolbar.addAction(self.btn_load_program)
        self.btn_inject_program = QAction("注入烧录器", self)
        self.btn_inject_program.triggered.connect(self._on_inject_program)
        self.toolbar.addAction(self.btn_inject_program)

        self.toolbar.addSeparator()

        self.btn_upload = QAction("⬆ 上传", self)
        self.btn_upload.triggered.connect(self._on_upload)
        self.toolbar.addAction(self.btn_upload)

        self.btn_download = QAction("⬇ 下载", self)
        self.btn_download.triggered.connect(self._on_download)
        self.toolbar.addAction(self.btn_download)

        self.toolbar.addSeparator()

        self.btn_mkdir = QAction("📁 新建文件夹", self)
        self.btn_mkdir.triggered.connect(self._on_mkdir)
        self.toolbar.addAction(self.btn_mkdir)

        self.btn_delete = QAction("🗑 删除", self)
        self.btn_delete.triggered.connect(self._on_delete)
        self.toolbar.addAction(self.btn_delete)

        self.toolbar.addSeparator()

        self.btn_refresh = QAction("🔄 刷新", self)
        self.btn_refresh.triggered.connect(self._on_refresh)
        self.toolbar.addAction(self.btn_refresh)

        self.toolbar.addSeparator()

        self.btn_firmware_upload = QAction("上传升级文件", self)
        self.btn_firmware_upload.setToolTip("选择烧录器固件 DAPlink.bin，加密后上传到镜像服务，客户凭提取码升级。")
        self.btn_firmware_upload.triggered.connect(self._on_firmware_upload)
        self.toolbar.addAction(self.btn_firmware_upload)

        # ── Central Widget ──
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # ── Title Banner ──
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
        self.lbl_loaded_program = QLabel("尚未载入程序")
        self.lbl_loaded_program.setTextFormat(Qt.PlainText)
        self.lbl_loaded_program.setAlignment(Qt.AlignCenter)
        self.lbl_loaded_program.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        banner_layout.addWidget(self.lbl_loaded_program, 1)
        status_layout = QVBoxLayout()
        status_layout.setSpacing(1)
        row1 = QHBoxLayout()
        row1.addStretch()
        self.lbl_status_icon = QLabel("●")
        self.lbl_status_icon.setStyleSheet("color: #e74c3c; font-size: 16px;")
        self.lbl_status_text = QLabel("未连接")
        self.lbl_status_text.setFont(QFont("Microsoft YaHei", 10))
        row1.addWidget(self.lbl_status_icon)
        row1.addWidget(self.lbl_status_text)
        status_layout.addLayout(row1)
        self.lbl_checksum = QLabel("Checksum(SUM32): --------")
        self.lbl_checksum.setFont(QFont("Consolas", 10))
        self.lbl_checksum.setAlignment(Qt.AlignVCenter | Qt.AlignRight)
        self.lbl_checksum.setToolTip("烧录器最近确认的主程序 SUM32。HEX 填洞计入，OPT 和算法不计。")
        status_layout.addWidget(self.lbl_checksum)
        banner_layout.addLayout(status_layout)
        layout.addWidget(self.banner)

        # ── Chip & OPT Selection Bar ──
        self.chip_opt_frame = QFrame()
        self.chip_opt_frame.setFrameShape(QFrame.StyledPanel)
        self.chip_opt_frame.setProperty("panel", True)
        chip_opt_layout = QVBoxLayout(self.chip_opt_frame)
        chip_opt_layout.setContentsMargins(12, 8, 12, 8)  # 减少竖向留白，900×600时芯片框不能覆盖配额框。
        chip_opt_layout.setSpacing(12)
        chip_opt_layout.setSizeConstraint(QLayout.SetMinimumSize)

        # 芯片显示别名和内部配置键分开，切换型号本身不访问设备。
        chip_bar = QGridLayout()
        chip_bar.setHorizontalSpacing(12)
        chip_bar.setVerticalSpacing(10)
        chip_bar.setColumnStretch(1, 1)
        chip_bar.addWidget(QLabel("芯片型号："), 0, 0)
        self.cmb_chip = ScrollSafeCombo()
        self.cmb_chip.setView(QListView())
        self.cmb_chip.setMinimumWidth(220)
        self.cmb_chip.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.cmb_chip.addItem("")  # empty default
        for model in self.opt_config.get_chip_models():
            self.cmb_chip.addItem(CHIP_DISPLAY_NAMES.get(model, model), model)
        self.cmb_chip.currentIndexChanged.connect(self._on_chip_changed)
        chip_bar.addWidget(self.cmb_chip, 0, 1)
        self.btn_opt_toggle = QPushButton("OPT 配置 ▲")
        self.btn_opt_toggle.setCheckable(True)
        self.btn_opt_toggle.setChecked(True)
        self.btn_opt_toggle.clicked.connect(self._toggle_opt_panel)
        chip_bar.addWidget(self.btn_opt_toggle, 0, 2)
        button_width = max(120, self.fontMetrics().horizontalAdvance("OPT 配置 ▼") + 32)
        for control in (self.cmb_chip, self.btn_opt_toggle):
            control.setFixedHeight(self.control_height)
        self.btn_opt_toggle.setFixedWidth(button_width)
        self.chk_opt = QCheckBox("包含 OPT")
        self.chk_opt.setChecked(True)
        self.chk_opt.setEnabled(False)
        self.chk_opt.setMinimumHeight(self.control_height)
        chip_bar.addWidget(self.chk_opt, 0, 3)
        self.chk_channel_b = QCheckBox("启用通道 B（双通道烧录）")
        self.chk_channel_b.setToolTip("不勾选时仅使用通道 A；勾选后两路可独立烧录。")
        chip_bar.addWidget(QLabel("烧录通道："), 1, 0)
        chip_bar.addWidget(self.chk_channel_b, 1, 1, 1, 3)

        chip_bar.addWidget(QLabel("烧录次数："), 2, 0)
        quota_row = QHBoxLayout()
        quota_row.setSpacing(10)
        self.chk_quota = QCheckBox("启用次数限制")
        self.spin_quota = QSpinBox()
        self.spin_quota.setRange(0, BURN_QUOTA_MAX)
        self.spin_quota.setValue(100)
        self.spin_quota.setSuffix(" 次")
        self.spin_quota.setToolTip("设备烧录次数随注入或发布的程序保存。0 次表示额度已用尽，不勾选表示不限。")
        self.spin_quota.setMinimumWidth(100)
        self.chk_quota.toggled.connect(self._update_toolbar_state)
        quota_row.addWidget(self.chk_quota)
        quota_row.addWidget(self.spin_quota)
        quota_row.addStretch()
        chip_bar.addLayout(quota_row, 2, 1, 1, 3)

        chip_bar.addWidget(QLabel("镜像号："), 3, 0)
        image_row = QHBoxLayout()
        image_row.setSpacing(10)
        self.cmb_image = ScrollSafeCombo()
        self.cmb_image.setView(QListView())
        self.cmb_image.setAccessibleName("镜像号")
        self.cmb_image.addItem("不指定（普通注入）", None)
        for slot in range(IMAGE_SLOTS):
            self.cmb_image.addItem(f"{slot:03d}", slot)
        self.cmb_image.setToolTip("选择镜像号后，注入和拉取将覆盖烧录器内的该槽并切换到该镜像。")
        self.cmb_image.currentIndexChanged.connect(self._update_toolbar_state)
        image_row.addWidget(self.cmb_image)
        self.btn_remote_image = QPushButton("镜像推取")
        self.btn_remote_image.setToolTip("推送、查询或拉取所选镜像号。查询可在未连接烧录器时使用。")
        self.btn_remote_image.clicked.connect(self._on_remote_image)
        image_row.addWidget(self.btn_remote_image)
        image_row.addWidget(QLabel("烧录说明："))
        self.edit_image_desc = QLineEdit()
        self.edit_image_desc.setAccessibleName("烧录说明")
        self.edit_image_desc.setMaxLength(33)
        self.edit_image_desc.setPlaceholderText("选填，中文说明（≤16 个汉字或等宽字符）")
        self.edit_image_desc.setToolTip("写入烧录器主界面的说明行；每条镜像最多 16 个不同汉字，"
                                        "镜像表里保存 ASCII 简写。")
        image_row.addWidget(self.edit_image_desc, 1)
        chip_bar.addLayout(image_row, 3, 1, 1, 3)
        chip_opt_layout.addLayout(chip_bar)

        self.opt_preview_row = QWidget()
        self.opt_preview_row.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        preview_layout = QHBoxLayout(self.opt_preview_row)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.setSpacing(10)
        preview_label = QLabel("OPT 数据预览：")
        preview_layout.addWidget(preview_label)
        self.lbl_opt_preview = QLineEdit()
        self.lbl_opt_preview.setReadOnly(True)
        self.lbl_opt_preview.setFixedHeight(self.control_height)
        self.lbl_opt_preview.setStyleSheet(
            "font-family: Consolas; font-size: 10pt; background: #f3f6fa; color: #24364b;")
        preview_label.setBuddy(self.lbl_opt_preview)
        preview_layout.addWidget(self.lbl_opt_preview, 1)
        self.lbl_rdp_state = QLabel()
        self.lbl_rdp_state.setMinimumWidth(self.fontMetrics().horizontalAdvance("读保护已开启") + 16)
        self.lbl_rdp_state.setToolTip("当前 OPT 配置预览，不是芯片回读结果。")
        self.lbl_rdp_state.setAlignment(Qt.AlignCenter)
        self.lbl_rdp_state.setFixedHeight(self.control_height)
        preview_layout.addWidget(self.lbl_rdp_state)
        chip_opt_layout.addWidget(self.opt_preview_row)

        self.opt_scroll = QScrollArea()
        self.opt_scroll.setObjectName("optScroll")
        self.opt_scroll.setWidgetResizable(True)
        self.opt_scroll.setMinimumHeight(48)  # 小窗口及上传进度条出现时允许滚动查看OPT，保持配额控件完整尺寸。
        self.opt_scroll.setVisible(True)
        self.opt_content = QWidget()
        self.opt_scroll.setWidget(self.opt_content)
        chip_opt_layout.addWidget(self.opt_scroll)

        self.workspace = QSplitter(Qt.Vertical)
        self.workspace.setChildrenCollapsible(False)
        self.workspace.addWidget(self.chip_opt_frame)
        layout.addWidget(self.workspace, 1)
        # ── Splitter: Local + Remote ──
        splitter = QSplitter(Qt.Horizontal)

        # Local files
        local_frame = QFrame()
        local_frame.setFrameShape(QFrame.StyledPanel)
        local_frame.setProperty("panel", True)
        local_layout = QVBoxLayout(local_frame)
        local_layout.setContentsMargins(4, 4, 4, 4)
        lbl_local = QLabel("💻 本地电脑")
        lbl_local.setFont(QFont("Microsoft YaHei", 10, QFont.Bold))
        local_layout.addWidget(lbl_local)

        self.local_tree = QTreeWidget()
        self.local_tree.setMinimumHeight(32)  # 文件区可在小窗口收缩，给OPT和配额区域留出空间。
        self.local_tree.setHeaderLabels(["名称", "大小", "类型"])
        self.local_tree.setRootIsDecorated(False)
        self.local_tree.setAlternatingRowColors(True)
        self.local_tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.local_tree.header().resizeSection(1, 80)
        self.local_tree.header().resizeSection(2, 60)
        self.local_tree.itemDoubleClicked.connect(self._on_local_double_click)
        local_layout.addWidget(self.local_tree)

        self.local_path_edit = QLabel("请选择文件夹...")
        self.local_path_edit.setFont(QFont("Consolas", 8))
        self.local_path_edit.setStyleSheet("color: #888; padding: 2px;")
        local_layout.addWidget(self.local_path_edit)

        btn_browse = QPushButton("📂 浏览文件夹...")
        btn_browse.clicked.connect(self._on_browse_local)
        local_layout.addWidget(btn_browse)

        splitter.addWidget(local_frame)

        # Remote files
        remote_frame = QFrame()
        remote_frame.setFrameShape(QFrame.StyledPanel)
        remote_frame.setProperty("panel", True)
        remote_layout = QVBoxLayout(remote_frame)
        remote_layout.setContentsMargins(4, 4, 4, 4)
        lbl_remote = QLabel("🔧 设备 (SPI Flash)")
        lbl_remote.setFont(QFont("Microsoft YaHei", 10, QFont.Bold))
        remote_layout.addWidget(lbl_remote)

        self.remote_tree = QTreeWidget()
        self.remote_tree.setMinimumHeight(32)  # 保持两侧文件区一致，不再以默认最小高度挤压上方配置框。
        self.remote_tree.setHeaderLabels(["名称", "大小", "类型"])
        self.remote_tree.setRootIsDecorated(False)
        self.remote_tree.setAlternatingRowColors(True)
        self.remote_tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.remote_tree.header().resizeSection(1, 80)
        self.remote_tree.header().resizeSection(2, 60)
        self.remote_tree.itemDoubleClicked.connect(self._on_remote_double_click)
        self.remote_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.remote_tree.customContextMenuRequested.connect(self._on_remote_context_menu)
        remote_layout.addWidget(self.remote_tree)

        # Remote navigation: path input + buttons
        nav_layout = QHBoxLayout()
        nav_layout.addWidget(QLabel("路径:"))
        self.remote_path_input = QLineEdit("/")
        self.remote_path_input.setFont(QFont("Consolas", 9))
        self.remote_path_input.returnPressed.connect(self._on_go_path)
        nav_layout.addWidget(self.remote_path_input, 1)
        btn_go = QPushButton("转到")
        btn_go.setMinimumWidth(48)
        btn_go.clicked.connect(self._on_go_path)
        nav_layout.addWidget(btn_go)
        btn_up = QPushButton("上级")
        btn_up.setMinimumWidth(48)
        btn_up.clicked.connect(self._on_remote_up)
        nav_layout.addWidget(btn_up)
        btn_root = QPushButton("/")
        btn_root.setFixedWidth(30)
        btn_root.clicked.connect(lambda: self._navigate_remote("/"))
        nav_layout.addWidget(btn_root)
        remote_layout.addLayout(nav_layout)

        splitter.addWidget(remote_frame)
        splitter.setChildrenCollapsible(False)
        splitter.setSizes([450, 450])
        self.workspace.addWidget(splitter)
        self._expanded_sizes = [320, 240]
        self.btn_opt_toggle.setChecked(False)
        self._toggle_opt_panel()
        self.workspace.handle(1).setToolTip("上下拖动，调整配置区与文件区高度")
        splitter.handle(1).setToolTip("左右拖动，调整本地与设备文件区宽度")

        # ── Progress Bar ──
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.progress.setTextVisible(True)
        layout.addWidget(self.progress)

        # ── Status Bar ──
        self.statusBar().showMessage("就绪")

    def _apply_style(self):
        self.setStyleSheet("""
            QWidget { font-family: 'Microsoft YaHei'; font-size: 10pt; }
            QMainWindow { background: #eef2f7; }
            QFrame#banner { background: #ffffff; border: 1px solid #dde4ec; border-radius: 8px; }
            QLabel#productTitle { color: #24364b; font-size: 12pt; font-weight: bold; }
            QSplitter::handle { background: #d5dfe9; border-radius: 3px; }
            QSplitter::handle:vertical { height: 7px; margin: 1px 0; }
            QSplitter::handle:horizontal { width: 7px; margin: 0 1px; }
            QSplitter::handle:hover, QSplitter::handle:pressed { background: #4784b5; }
            QToolBar {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 #ffffff, stop:1 #e9eef4);
                border: none;
                border-bottom: 2px solid #4e9fd1;
                spacing: 6px;
                padding: 5px;
            }
            QToolBar QToolButton {
                padding: 6px 8px;
                border: 1px solid #c3cede;
                border-radius: 6px;
                background: #ffffff;
                font-family: 'Microsoft YaHei';
                font-size: 13px;
                color: #2b3a4a;
            }
            QToolBar QToolButton:hover {
                background: #4e9fd1;
                border-color: #2b5876;
                color: #ffffff;
            }
            QToolBar QToolButton:pressed { background: #2b5876; color: #ffffff; }
            QToolBar QToolButton:disabled { color: #aeb8c4; background: #f3f5f8; }
            QToolBar::separator { background: #d0d8e3; width: 1px; margin: 4px 2px; }
            QFrame[panel="true"] {
                background: #ffffff; border-radius: 8px; border: 1px solid #dde4ec;
            }
            QLabel { border: none; background: transparent; color: #2b3a4a; }
            QScrollArea#optScroll { border: none; background: #ffffff; }
            QScrollArea#optScroll > QWidget > QWidget { background: #ffffff; }
            QTreeWidget {
                border: 1px solid #dde4ec; border-radius: 6px;
                font-size: 12px; background: #fbfcfe;
                alternate-background-color: #f2f6fb;
            }
            QTreeWidget::item { padding: 4px; }
            QTreeWidget::item:selected { background: #4e9fd1; color: #ffffff; }
            QHeaderView::section {
                background: #eaf1f8; border: none;
                border-bottom: 2px solid #4e9fd1; padding: 5px;
                font-weight: bold; color: #2b5876;
            }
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
        for action in (self.btn_upload, self.btn_download, self.btn_mkdir, self.btn_delete, self.btn_refresh):
            action.setEnabled(ready)
        self.btn_load_program.setEnabled(idle)
        self.btn_inject_program.setEnabled(ready and self.loaded_program is not None and self.current_chip is not None)
        self.remote_tree.setEnabled(ready)
        self.remote_path_input.setEnabled(ready)
        self.cmb_chip.setEnabled(idle)
        self.btn_opt_toggle.setEnabled(idle and self.current_chip is not None)
        self.chk_opt.setEnabled(idle and self.current_chip is not None)
        self.chk_channel_b.setEnabled(idle)
        self.opt_content.setEnabled(idle)
        self.chk_quota.setEnabled(idle)
        self.spin_quota.setEnabled(idle and self.chk_quota.isChecked())
        self.cmb_image.setEnabled(idle)
        slot = self.cmb_image.currentData()
        self.btn_remote_image.setEnabled(idle and not disk_mode and slot is not None)
        self.edit_image_desc.setEnabled(idle and slot is not None)
        self.btn_inject_program.setToolTip("将已载入的程序和当前配置写入烧录器。" if slot is None else
                                           f"将已载入的程序和当前配置写入镜像 {slot:03d}，覆盖该槽。")

    def _set_import_state(self, active):
        self.import_in_progress = active
        if active:
            self.lbl_checksum.setText("Checksum(SUM32): --------")  # 新导入开始即清除旧值，上传期间不显示未验证值。
        self.remote_tree.setEnabled(not active)
        self.remote_path_input.setEnabled(not active)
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

        slot = self.cmb_image.currentData()
        if slot is None or self.import_in_progress or self._usb_busy:
            return
        was_connected = self.device.is_connected()
        job = self._connection_job
        opening_connection = job is not None and not job.probe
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
                    self._navigate_remote(self.current_remote_path if was_connected else "/")
                    checksum = dialog.last_pull.get("checksum")
                    value = "--------" if checksum is None else f"{checksum:08X}"
                    self.lbl_checksum.setText(f"Checksum(SUM32): {value}")
            elif opening_connection and self._connection_job is None and self._can_use_usb():
                self._navigate_remote("/")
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
            self._navigate_remote("/")
        if self._remote_dialog is not None:
            self._remote_dialog.set_pull_available(True)
        self._update_toolbar_state()

    def _show_connected(self):
        self.lbl_status_icon.setStyleSheet("color: #21814d; font-size: 16px;")
        self.lbl_status_text.setText("已连接")
        self.lbl_status_text.setToolTip("断电后会自动重新连接")
        self.statusBar().showMessage("烧录器已连接")

    def _show_offline(self, text):
        self.lbl_status_icon.setStyleSheet("color: #a36616; font-size: 16px;")
        self.lbl_status_text.setText(text)
        self.lbl_status_text.setToolTip("")
        self.remote_tree.clear()
        self.lbl_checksum.setText("Checksum(SUM32): --------")
        self.statusBar().showMessage(text)

    def _on_disconnect(self):
        self._watch_connection = False
        self._connection_timer.stop()
        if self._connection_job is None:
            self.device.disconnect()
            self.device.identity = None
        self._show_offline("已断开")
        self._update_toolbar_state()

    # ── Remote Navigation ──

    def _navigate_remote(self, path):
        if not self._can_use_usb():
            return
        self.current_remote_path = path
        self.remote_path_input.setText(path)
        self.statusBar().showMessage(f"正在列出 {path} ...")
        worker = ListDirWorker(self.device, path)
        self._start_worker(worker, self._list_done)

    def _list_done(self, entries, error):
        self.remote_tree.clear()
        if error:
            self.statusBar().showMessage(f"错误: {error}")
            return

        # Add parent directory entry
        if self.current_remote_path != "/":
            item = QTreeWidgetItem(["..", "", "DIR"])
            item.setData(0, Qt.UserRole, ("DIR", ".."))
            item.setForeground(0, QColor("#4285f4"))
            self.remote_tree.addTopLevelItem(item)

        for entry_type, name in entries:
            if entry_type == 'DIR':
                item = QTreeWidgetItem([name, "", "DIR"])
                item.setForeground(0, QColor("#4285f4"))
                item.setForeground(2, QColor("#4285f4"))
            else:
                item = QTreeWidgetItem([name, "", "FILE"])
            item.setData(0, Qt.UserRole, (entry_type, name))
            self.remote_tree.addTopLevelItem(item)

        self.statusBar().showMessage(f"{self.current_remote_path} 共 {len(entries)} 项")

    def _on_remote_double_click(self, item, col):
        entry_type, name = item.data(0, Qt.UserRole)
        if entry_type == 'DIR':
            if name == "..":
                self._on_remote_up()
            else:
                new_path = self.current_remote_path.rstrip('/') + '/' + name
                self._navigate_remote(new_path)

    def _on_go_path(self):
        path = self.remote_path_input.text().strip()
        if not path:
            path = "/"
        if not path.startswith("/"):
            path = "/" + path
        self._navigate_remote(path)

    def _on_remote_up(self):
        if self.current_remote_path == "/":
            return
        parts = self.current_remote_path.rstrip('/').split('/')
        parent = '/'.join(parts[:-1]) or '/'
        self._navigate_remote(parent)

    def _on_refresh(self):
        self._navigate_remote(self.current_remote_path)

    # ── Local Browser ──

    def _on_browse_local(self):
        folder = QFileDialog.getExistingDirectory(self, "Select Local Folder")
        if folder:
            self._load_local_folder(folder)

    def _load_local_folder(self, folder):
        self.local_path_edit.setText(folder)
        self.local_tree.clear()
        try:
            entries = sorted(os.listdir(folder), key=lambda x: (not os.path.isdir(os.path.join(folder, x)), x.lower()))
            for name in entries:
                full = os.path.join(folder, name)
                if os.path.isdir(full):
                    item = QTreeWidgetItem([name, "", "DIR"])
                    item.setForeground(0, QColor("#4285f4"))
                    item.setData(0, Qt.UserRole, ("DIR", full))
                else:
                    size = os.path.getsize(full)
                    size_str = self._format_size(size)
                    item = QTreeWidgetItem([name, size_str, "FILE"])
                    item.setData(0, Qt.UserRole, ("FILE", full))
                self.local_tree.addTopLevelItem(item)
        except Exception as e:
            self.statusBar().showMessage(f"Error listing local folder: {e}")

    def _on_local_double_click(self, item, col):
        entry_type, path = item.data(0, Qt.UserRole)
        if entry_type == 'DIR':
            self._load_local_folder(path)

    @staticmethod
    def _format_size(size):
        if size < 1024:
            return f"{size} B"
        elif size < 1024 * 1024:
            return f"{size/1024:.1f} KB"
        else:
            return f"{size/1024/1024:.1f} MB"

    # ── Upload / Download ──

    def _on_upload(self):
        if not self._can_use_usb():
            return
        files, _ = QFileDialog.getOpenFileNames(self, "选择要上传的文件")
        if files:
            self._upload_queue = [(p, self.current_remote_path.rstrip('/') + '/' + os.path.basename(p)) for p in files]
            self._start_transfer('push', *self._upload_queue.pop(0))

    def _on_download(self):
        if not self.device.is_connected():
            return
        item = self.remote_tree.currentItem()
        if not item:
            QMessageBox.information(self, "提示", "请先在设备上选择一个文件。")
            return
        entry_type, name = item.data(0, Qt.UserRole)
        if entry_type != 'FILE':
            QMessageBox.information(self, "提示", "请选择文件(不是目录)。")
            return

        save_path, _ = QFileDialog.getSaveFileName(self, "另存为", name)
        if not save_path:
            return
        remote_path = self.current_remote_path.rstrip('/') + '/' + name
        self._start_transfer('pull', remote_path, save_path)

    def _start_transfer(self, mode, src, dst):
        self.progress.setVisible(True)
        self.progress.setValue(0)
        name = os.path.basename(src if mode == 'push' else dst)
        direction = "上传" if mode == 'push' else "下载"
        self.statusBar().showMessage(f"正在{direction} {name} ...")

        worker = TransferWorker(self.device, mode, src, dst)
        worker.progress.connect(self._transfer_progress)
        self._start_worker(worker, self._transfer_done)

    def _transfer_progress(self, current, total):
        if total > 0:
            pct = current * 100 // total
            self.progress.setValue(pct)
            self.progress.setFormat(f"{self._format_size(current)} / {self._format_size(total)} ({pct}%)")

    def _transfer_done(self, nbytes, error):
        self.progress.setVisible(False)
        if error:
            self._upload_queue.clear()
            self.statusBar().showMessage(f"传输失败: {error}")
            QMessageBox.warning(self, "错误", f"传输失败:\n{error}")
        elif self._upload_queue:
            self._start_transfer('push', *self._upload_queue.pop(0))
        else:
            self.statusBar().showMessage(f"传输完成: {self._format_size(nbytes)}")
            self._navigate_remote(self.current_remote_path)

    # ── Mkdir / Delete ──

    def _on_mkdir(self):
        if not self.device.is_connected():
            return
        name, ok = QInputDialog.getText(self, "新建文件夹", "文件夹名称:")
        if ok and name:
            path = self.current_remote_path.rstrip('/') + '/' + name
            self._start_worker(ActionWorker(self.device, 'mkdir', path), self._action_done)

    def _on_delete(self):
        if not self.device.is_connected():
            return
        item = self.remote_tree.currentItem()
        if not item:
            return
        entry_type, name = item.data(0, Qt.UserRole)
        if name == "..":
            return
        reply = QMessageBox.question(self, "确认删除", f"确定删除 '{name}' ？",
                                     QMessageBox.Yes | QMessageBox.No)
        if reply == QMessageBox.Yes:
            path = self.current_remote_path.rstrip('/') + '/' + name
            self._start_worker(ActionWorker(self.device, 'rm', path), self._action_done)

    def _on_remote_context_menu(self, pos):
        item = self.remote_tree.itemAt(pos)
        if not item:
            return
        entry_type, name = item.data(0, Qt.UserRole)
        if name == "..":
            return

        menu = QApplication.instance().style()  # just use a simple approach
        from PyQt5.QtWidgets import QMenu
        menu = QMenu(self)
        if entry_type == 'FILE':
            act_download = menu.addAction("下载")
            act_download.triggered.connect(self._on_download)
        act_delete = menu.addAction("删除")
        act_delete.triggered.connect(self._on_delete)
        menu.exec_(self.remote_tree.viewport().mapToGlobal(pos))

    def _action_done(self, ok, msg):
        if ok:
            self.statusBar().showMessage("完成")
        else:
            self.statusBar().showMessage(f"错误: {msg}")
        self._navigate_remote(self.current_remote_path)

    # ── OPT Configuration ──

    def _toggle_opt_panel(self):
        visible = self.btn_opt_toggle.isChecked()
        if not visible and self.workspace.isVisible() and not self.opt_scroll.isHidden():
            self._expanded_sizes = self.workspace.sizes()
        self.opt_preview_row.setVisible(visible)
        self.opt_scroll.setVisible(visible)
        if visible:
            self.chip_opt_frame.setMaximumHeight(16777215)  # QWIDGETSIZE_MAX
            self.workspace.setSizes(self._expanded_sizes)
        else:
            self.chip_opt_frame.setMaximumHeight(self.chip_opt_frame.sizeHint().height())
        self.btn_opt_toggle.setText("OPT 配置 ▲" if visible else "OPT 配置 ▼")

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
        self.current_model = self.cmb_chip.itemData(index) or ''
        if not self.current_model:
            self.current_chip = None
            self.chk_opt.setChecked(False)
            self.btn_opt_toggle.setChecked(False)
            self._toggle_opt_panel()
            self._clear_opt_ui()
            self._update_toolbar_state()
            return
        self.current_chip = self.opt_config.get_chip(self.current_model)
        self.chk_opt.setChecked(True)
        self._build_opt_ui()
        # auto-expand panel when chip selected
        if not self.opt_scroll.isVisible():
            self.btn_opt_toggle.setChecked(True)
            self._toggle_opt_panel()
        self._update_toolbar_state()

    def _clear_opt_ui(self):
        self._opt_widgets.clear()
        self.lbl_opt_preview.clear()
        self.lbl_rdp_state.clear()
        if self.opt_content:
            self.opt_content.deleteLater()
        self.opt_content = QWidget()
        self.opt_scroll.setWidget(self.opt_content)

    def _build_opt_ui(self):
        self._clear_opt_ui()
        if not self.current_chip:
            return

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
                widget = self._build_field_widget(field, grp)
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

    def _build_field_widget(self, field, parent):
        options = field.get('options', [])
        default = field.get('default')

        if field.get('byte'):
            combo = ScrollSafeCombo(parent)
            combo.setView(QListView())
            combo.setFixedHeight(self.control_height)
            default_idx = 0
            for i, opt in enumerate(options):
                combo.addItem(opt['label'], opt['value'])
                if default is not None and opt['value'] == default:
                    default_idx = i
            combo.setCurrentIndex(default_idx)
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
                    if default is not None and opt['value'] == default:
                        radio.setChecked(True)
                hbox.addStretch()
                container._btn_group = group
                return container
            else:
                cb = QCheckBox(parent)
                if default is not None:
                    cb.setChecked(default != 0)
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

    def _on_load_program(self):
        if self._usb_busy or self.import_in_progress:
            return
        file_path, _ = QFileDialog.getOpenFileName(
            self, "从文件载入程序", "", "程序文件 (*.bin *.hex);;BIN (*.bin);;HEX (*.hex)")
        if not file_path:
            return
        try:
            loaded = LoadedProgram.from_file(file_path)
        except Exception as exc:
            QMessageBox.warning(self, "载入失败", str(exc))
            return
        self.loaded_program = loaded
        source = Path(file_path).name
        short_name = self.lbl_loaded_program.fontMetrics().elidedText(source, Qt.ElideMiddle, 250)
        self.lbl_loaded_program.setText(f"已载入 {short_name}  ·  {len(loaded.data):,} 字节")
        self.lbl_loaded_program.setToolTip(f"源文件：{file_path}\n程序名：{loaded.name}\n程序大小：{len(loaded.data):,} 字节")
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
        slot = self.cmb_image.currentData()
        image_target = None
        note_data = b""
        scratch = None
        try:
            if not self._valid_name(algorithm_name, require_bin=True):
                raise ValueError("所选芯片的算法配置无效。")
            if slot is not None:
                note_data, record_desc = _note_for_text(self.edit_image_desc.text().strip())
                image_target = ImageTarget(slot, self.current_model, record_desc)
                image_target.stage_request(algorithm_name)
                if not 0 < len(loaded.data) <= IMAGE_FW_MAX:
                    raise ValueError(f"镜像程序应为 1–{IMAGE_FW_MAX} 字节。")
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
            if image_target is None and not self._valid_name(worker.program_name, require_bin=True):
                raise ValueError("普通注入的程序名需为 1–31 个 ASCII 字符的 .bin。")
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
        """按当前 UI 值构造 OPT 二进制（长度 = 配置里定义的 word 范围）。"""
        chip = self.current_chip
        words = chip['opt_words']

        addresses = [int(w['address'], 16) for w in words]
        base_addr = min(addresses)
        end_addr = max(addresses) + 2
        # 文件长度按实际定义的 word 生成(MM32G0001 为 10 字节: OPT0~WRP0)。
        # 算法会按 opt_size(16B) 写入, 但固件已用 0xFF 预填缓冲区,
        # 超出文件的部分写进去就是"未编程", 安全; 而校验也只比对文件长度,
        # 不会去读 OPT 区后面那些读不回来的保留字节。
        total = end_addr - base_addr
        buf = bytearray([0xFF] * total)

        for w in words:
            offset = int(w['address'], 16) - base_addr
            if offset + 2 > total:
                continue

            byte_fields = [f for f in w.get('fields', []) if f.get('byte')]
            bit_fields = [f for f in w.get('fields', []) if 'bit' in f]

            if byte_fields:
                user_val = self._get_field_value(byte_fields[0]['name'])
                low_byte = user_val if user_val is not None else byte_fields[0].get('default', 0xFF)
            else:
                low_byte = 0xFF
                for f in bit_fields:
                    user_val = self._get_field_value(f['name'])
                    if user_val is None:
                        user_val = f.get('default', 1)
                    if user_val:
                        low_byte |= (1 << f['bit'])
                    else:
                        low_byte &= ~(1 << f['bit'])

            # 半字格式 = 低字节(值) + 高字节(值的反码)。
            # 高字节必须严格等于 ~低字节, 芯片会按这个规则校验/规范化:
            # 实测低字节 0xFF 时, 写 0xFFFF 读回是 0x00FF —— 反码位被纠正为 0x00。
            # 所以这里统一按反码规则算, 不要特判 0xFF。
            value = (((~low_byte) & 0xFF) << 8) | low_byte
            buf[offset:offset + 2] = struct.pack('<H', value)

        return buf

    def _import_done(self, ok, msg):
        self.progress.setVisible(False)
        quota_result = getattr(self.worker, 'quota_result', None)
        if ok:
            # 兼容既有完成回调；只有新导入线程保留的已验证校验值才显示。
            checksum = getattr(self.worker, 'checksum', None)
            if checksum is not None:
                self.lbl_checksum.setText(f"Checksum(SUM32): {checksum:08X}")
            target = getattr(self.worker, 'image_target', None)
            ready = (f"镜像 {target.slot:03d} 已写入并设为当前镜像。" if target is not None
                     else "程序已注入，设备已进入烧录界面。")
            if target is None and self.loaded_program is not None and self.worker.program_name != self.loaded_program.name:
                ready += f" 设备文件名：{self.worker.program_name}"
            self.statusBar().showMessage(ready + ("烧录次数已重新加载。" if quota_result is not None else ""))
            QMessageBox.information(self, "注入完成", ready + "\n"
                                    "自动模式检测到芯片后开始烧录；手动模式按中键开始。\n"
                                    "本次烧录次数设置已写入烧录器。")
        else:
            self.lbl_checksum.setText("Checksum(SUM32): --------")  # 导入失败不得保留此前成功值。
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
