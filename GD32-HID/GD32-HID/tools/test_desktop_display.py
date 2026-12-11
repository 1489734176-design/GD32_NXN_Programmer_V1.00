"""Screen changes must not clip options or modify the operator's burn configuration.

Default: offscreen unit tests. On a Windows mixed-DPI desktop, use
QT_QPA_PLATFORM=windows python test_desktop_display.py --monitor-roundtrip
for an invisible, non-activating window test (does not change the display settings).
"""
import os
import sys
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from desktop_qt import configure_high_dpi, fit_frame
from PyQt5.QtCore import QPoint, QRect, QSize, Qt
from PyQt5.QtGui import QScreen
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QButtonGroup, QLabel
from customer_writer import CustomerWriter
from daplink_manager import DAPLinkManager


def hidden_window(window):
    window.setAttribute(Qt.WA_ShowWithoutActivating)
    window.setWindowFlag(Qt.WindowDoesNotAcceptFocus)
    window.setWindowOpacity(0)
    window.show()
    QTest.qWait(35)


def select_options(window):
    window.cmb_chip.setCurrentIndex(window.cmb_chip.findData('NX32F003TS'))
    window.btn_opt_page.trigger()
    window._opt_widgets['RPO'].setCurrentIndex(1)
    window._opt_widgets['Data0_bit0'].click()
    window.chk_quota.setChecked(True)
    window.spin_quota.setValue(23)
    window.edit_image_desc.setText('24pin')
    return (window._opt_widgets['RPO'], window.lbl_opt_preview.text())


def check_options(window, original):
    assert window.pages.currentWidget() is window.opt_page and window.current_model == 'NX32F003TS'
    assert (window._opt_widgets['RPO'], window.lbl_opt_preview.text()) == original
    assert window.chk_opt.isChecked() and window.chk_quota.isChecked() and window.spin_quota.value() == 23
    assert window.edit_image_desc.text() == '24pin'
    for label in window.opt_content.findChildren(QLabel):
        assert label.width() >= label.fontMetrics().horizontalAdvance(label.text()), label.text()
    for group in window.opt_content.findChildren(QButtonGroup):
        left, right = sorted(group.buttons(), key=lambda w: w.x())
        assert left.geometry().right() < right.x()
        for button in (left, right):
            assert button.width() >= button.sizeHint().width(), button.text()


class DisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        configure_high_dpi()
        cls.app = QApplication.instance() or QApplication([])

    def test_fit_preserves_usable_geometry_and_handles_negative_coordinates(self):
        area = QRect(-2560, 20, 960, 540)
        normal = QRect(-2500, 55, 610, 420)
        self.assertEqual(fit_frame(normal, area), normal)
        self.assertEqual(fit_frame(QRect(850, -200, 1100, 700), area), area)
        self.assertEqual(fit_frame(QRect(20, 800, 600, 400), area), QRect(-2200, 160, 600, 400))
        self.assertEqual(fit_frame(normal, QRect()), normal)

    def test_display_removal_and_restore_keeps_editors_and_maximized_state(self):
        window = DAPLinkManager(auto_connect=False)
        self.addCleanup(window.close)
        hidden_window(window)
        original = select_options(window)
        window.resize(950, 680)
        screen = window.windowHandle().screen()
        smaller = QRect(20, 25, 640, 430)
        with patch.object(QScreen, 'availableGeometry', return_value=smaller):
            # Exercise Qt signal delivery without disconnecting a physical screen.
            self.app.screenRemoved.emit(screen)
            self.app.primaryScreenChanged.emit(screen)
            QTest.qWait(150)
            self.assertTrue(smaller.contains(window.frameGeometry()), window.frameGeometry())
            check_options(window, original)
        window.showMaximized()
        self.app.screenAdded.emit(screen)
        window.windowHandle().screenChanged.emit(screen)
        QTest.qWait(30)
        self.assertTrue(window.isMaximized())
        check_options(window, original)


def native_roundtrip():
    configure_high_dpi()
    app = QApplication([])
    app.setStyle('Fusion')
    screens = app.screens()
    if app.platformName() != 'windows' or len({s.devicePixelRatio() for s in screens}) < 2:
        raise SystemExit('Requires Windows and two monitors with different Windows scale settings')
    first = app.primaryScreen()
    second = next(s for s in screens if s.devicePixelRatio() != first.devicePixelRatio())
    for window in (DAPLinkManager(auto_connect=False), CustomerWriter()):
        hidden_window(window)
        try:
            full = isinstance(window, DAPLinkManager)
            if full:
                original = select_options(window)
            else:
                window.code.setText('test-only')
            # Use a client size that fits on both monitors, so no shrinkage is
            # necessary. A DPR change must not double or halve its logical size.
            target = QSize(800, 540).boundedTo(first.availableGeometry().size() - QSize(80, 100))
            target = target.boundedTo(second.availableGeometry().size() - QSize(80, 100))
            QTest.qWait(100)
            window.resize(target)
            QTest.qWait(80)
            heights = []
            for screen in (first, second, first):
                handle = window.windowHandle()
                handle.setScreen(screen)
                window.move(screen.availableGeometry().topLeft() + QPoint(20, 20))
                QTest.qWait(150)
                assert handle.screen() is screen and abs(window.devicePixelRatioF() - screen.devicePixelRatio()) < 0.01
                assert screen.availableGeometry().contains(window.frameGeometry()), window.frameGeometry()
                assert window.size() == target, (screen.name(), window.size(), target)
                heights.append(window.fontMetrics().height())
                if full:
                    check_options(window, original)
                else:
                    assert window.code.text() == 'test-only'
                    assert all(w.width() >= w.minimumSizeHint().width() for w in (window.upgrade, window.query, window.pull))
                print(f'{type(window).__name__}: DPR={window.devicePixelRatioF():g}  frame={window.frameGeometry().getRect()}  font={heights[-1]} logical px')
            assert max(heights) - min(heights) <= 2 and heights[0] == heights[-1], heights
        finally:
            window.close()
    print('PASS mixed-DPI monitor round trip, no hardware or display settings changed')


if __name__ == '__main__':
    if sys.argv[1:] == ['--monitor-roundtrip']:
        native_roundtrip()
    else:
        unittest.main()
