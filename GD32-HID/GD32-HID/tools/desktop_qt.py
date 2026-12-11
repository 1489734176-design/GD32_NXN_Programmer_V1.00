import os

# ─── Qt 平台插件路径修复（必须在 import PyQt5 之前执行）───────────────────────
# 问题：工程路径含中文（6.烧录器）。Qt 5.15 的插件加载器使用 Win32 ANSI(非Unicode)
# 文件系统 API，解析出的插件路径会把中文变成 "???"，导致 qwindows.dll 加载失败，
# 弹出 "This application failed to start because no Qt platform plugin could be initialized"。
# 方案：显式指定 QT_PLUGIN_PATH / QT_QPA_PLATFORM_PLUGIN_PATH 为真实 Unicode 路径。
def _fix_qt_plugin_path():
    try:
        # 用 find_spec 定位 PyQt5 安装目录，绝不能在设置环境变量前 import PyQt5：
        # 某些 Python/PyQt5 组合会在 import 时提前加载 QtCore 并缓存坏插件路径。
        import importlib.util
        spec = importlib.util.find_spec("PyQt5")
        if spec is None or not spec.submodule_search_locations:
            return
        _pkg_dir = os.path.abspath(next(iter(spec.submodule_search_locations)))
        _plugins = os.path.join(_pkg_dir, "Qt5", "plugins")
        _platforms = os.path.join(_plugins, "platforms")
        if os.path.isdir(_platforms):
            # 无条件覆盖：Qt 会优先读这两个变量，覆盖它自己算出的 ANSI 坏路径。
            os.environ["QT_PLUGIN_PATH"] = _plugins
            os.environ["QT_QPA_PLATFORM_PLUGIN_PATH"] = _platforms
    except Exception:
        pass  # 交由 Qt 自己处理，不阻断启动


_fix_qt_plugin_path()
from PyQt5.QtCore import QCoreApplication, QEvent, QRect, QTimer, Qt
from PyQt5.QtGui import QGuiApplication


def configure_high_dpi():
    """Call before QApplication: use device-independent layout units on each monitor."""
    if QCoreApplication.instance() is None:
        QCoreApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
        QCoreApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)
        # Convert typographic points to logical pixels once, not using the old
        # primary monitor's DPI on top of the new monitor's device pixel ratio.
        QCoreApplication.setAttribute(Qt.AA_Use96Dpi)
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)


def fit_frame(frame, work_area):
    """Fit a normal top-level frame into one monitor, including negative desktop coordinates."""
    if work_area.isEmpty():
        return QRect(frame)
    size = frame.size().boundedTo(work_area.size())
    x = max(work_area.x(), min(frame.x(), work_area.right() + 1 - size.width()))
    y = max(work_area.y(), min(frame.y(), work_area.bottom() + 1 - size.height()))
    return QRect(x, y, size.width(), size.height())


class ScreenFitMixin:
    """Keep normal windows reachable after docking/undocking; Qt handles the DPI scaling."""
    def showEvent(self, event):
        super().showEvent(event)
        if not hasattr(self, '_screen_fit_timer'):
            # Coalesce the removal/addition/DPI events. Query the *current*
            # screen at delivery time; a removed QScreen may already be gone.
            self._preferred_client = self.normalGeometry().size() if self.isMaximized() else self.size()
            self._applying_fit = False
            self._screen_fit_timer = QTimer(self, singleShot=True)
            self._screen_fit_timer.timeout.connect(self._fit_to_screen)
            self._remember_resize = QTimer(self, singleShot=True)
            self._remember_resize.timeout.connect(self._remember_normal_size)
            app = QGuiApplication.instance()
            app.screenAdded.connect(self._watch_screen)
            app.screenRemoved.connect(self._queue_screen_fit)
            app.primaryScreenChanged.connect(self._queue_screen_fit)
            for screen in app.screens():
                self._watch_screen(screen)
        handle = self.windowHandle()
        if handle is not None and handle is not getattr(self, '_screen_fit_handle', None):
            self._screen_fit_handle = handle
            handle.screenChanged.connect(self._queue_screen_fit)
        self._queue_screen_fit()

    def _watch_screen(self, screen):
        screen.availableGeometryChanged.connect(self._queue_screen_fit)
        screen.geometryChanged.connect(self._queue_screen_fit)
        screen.logicalDotsPerInchChanged.connect(self._queue_screen_fit)
        self._queue_screen_fit()

    def _queue_screen_fit(self, *_):
        # On Windows, screenChanged can precede Qt's update of the native
        # frame margins. A zero-delay pass may still use the old DPI's margins.
        self._remember_resize.stop()
        self._screen_fit_timer.start(60)

    def _normal_window(self):
        return self.isVisible() and not self.windowState() & (Qt.WindowMaximized | Qt.WindowFullScreen | Qt.WindowMinimized)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if (hasattr(self, '_remember_resize') and self._normal_window() and
                not self._applying_fit and not self._screen_fit_timer.isActive()):
            # Resize and screenChanged need not arrive in the same order. A
            # transient native DPI resize must not become the user's new size.
            self._remember_resize.start(40)

    def _remember_normal_size(self):
        if self._normal_window() and not self._screen_fit_timer.isActive():
            self._preferred_client = self.size()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and hasattr(self, '_screen_fit_timer'):
            self._queue_screen_fit()

    def _fit_to_screen(self):
        if not self._normal_window():
            return  # Windows fits maximized windows; don't change their restore geometry.
        handle = self.windowHandle()
        screen = (handle.screen() if handle is not None else None) or QGuiApplication.primaryScreen()
        if screen is None or screen.availableGeometry().isEmpty():
            return
        frame = self.frameGeometry()
        decoration = frame.size() - self.size()
        # Remember the *logical* client size, not the transient native size or
        # the clamped size on a smaller screen. Returning can then restore it.
        preferred = self._preferred_client if self._preferred_client.isValid() else self.size()
        fitted = fit_frame(QRect(frame.topLeft(), preferred + decoration), screen.availableGeometry())
        self._applying_fit = True
        try:
            if fitted.size() != frame.size():
                self.resize(fitted.size() - decoration)
            if fitted.topLeft() != self.frameGeometry().topLeft():
                self.move(fitted.topLeft())
        finally:
            self._applying_fit = False
