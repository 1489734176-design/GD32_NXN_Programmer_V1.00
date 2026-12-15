#!/usr/bin/env python3
"""Native Qt layout/interaction checks; never connects to USB or writes bindings.

Run with the tools Python 3.12 venv. Optional: --screenshots <directory>.
Repeat with QT_SCALE_FACTOR=1.25 or 1.5 to check scaled layouts.
"""
import argparse
from pathlib import Path
from unittest.mock import patch

from desktop_qt import configure_high_dpi

from PyQt5.QtCore import QPoint, QPointF, QRect, Qt
from PyQt5.QtGui import QFont, QPalette, QWheelEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QGroupBox, QLabel, QRadioButton, QSplitter,
    QStyle, QStyleOptionGroupBox, QToolButton, QTreeWidget,
)

from daplink_manager import DAPLinkManager


def settle():
    QApplication.processEvents()
    QTest.qWait(40)


def bounds(widget, window):
    return QRect(widget.mapTo(window, QPoint()), widget.size())


def check_main_layout(window):
    assert window.pages.currentWidget() is window.main_page
    assert not window.opt_scroll.isVisible() and not window.lbl_opt_preview.isVisible()
    assert not window.findChildren(QSplitter) and not window.findChildren(QTreeWidget)
    actions = [action for action in window.toolbar.actions() if not action.isSeparator()]
    names = [action.text() for action in actions]
    assert names == ['U盘', '主界面', '打开Flash文件', 'OPT 配置', '上传升级文件'], names
    assert window.btn_main_page.isChecked() and not window.btn_opt_page.isChecked()
    visible = [window.toolbar.widgetForAction(a) for a in actions if window.toolbar.widgetForAction(a).isVisible()]
    hidden = [a for a in actions if not window.toolbar.widgetForAction(a).isVisible()]
    if hidden:
        extension = window.toolbar.findChild(QToolButton, 'qt_toolbar_ext_button')
        assert extension and extension.isVisible() and extension.menu(), names
        assert all(action in extension.menu().actions() for action in hidden), [a.text() for a in hidden]
    assert all(a.geometry().right() < b.x() for a, b in zip(visible, visible[1:]))
    assert bounds(window.banner, window).bottom() < bounds(window.toolbar, window).top()
    assert bounds(window.toolbar, window).bottom() < bounds(window.pages, window).top()
    assert window.lbl_status_text.font().pointSize() > window.font().pointSize() >= 12

    widgets = (window.cmb_chip, window.chk_channel_b, window.spin_quota, window.edit_image,
               window.edit_image_desc, window.data_summary)
    boxes = (window.cmb_chip, window.spin_quota, window.edit_image, window.edit_image_desc)
    assert len({(w.x(), w.width(), w.height()) for w in boxes}) == 1
    rows = [bounds(widget, window) for widget in widgets]
    assert all(below.top() - above.bottom() >= 10 for above, below in zip(rows, rows[1:])), rows
    summary = window.data_summary.layout()
    labels = [summary.itemAtPosition(row, 0).widget().text() for row in range(summary.rowCount())]
    assert labels == ['数据信息', 'FLASH 大小：', '已用 FLASH：', '文件 SUM32：']
    values = (window.lbl_flash_size, window.lbl_flash_used, window.lbl_file_checksum)
    assert len({value.x() for value in values}) == 1

    filename = window.lbl_loaded_program
    file_box = bounds(filename, window)
    assert filename.alignment() == Qt.AlignCenter and filename.height() >= 42
    assert bounds(window.main_scroll, window).bottom() < file_box.top()
    cloud, inject = window.btn_remote_image, window.btn_inject_program
    assert file_box.bottom() < bounds(inject, window).top()
    assert file_box.left() == bounds(cloud, window).left() and file_box.right() == bounds(inject, window).right()
    assert cloud.text() == '云端镜像推取'
    assert cloud.y() == inject.y() and cloud.geometry().right() < inject.x()
    assert abs(cloud.width() - inject.width()) <= 1 and cloud.height() == inject.height() >= 48
    window.progress.show()
    settle()
    assert bounds(inject, window).bottom() < bounds(window.progress, window).top()
    assert window.progress.visibleRegion().contains(window.progress.rect().center())
    window.main_scroll.ensureWidgetVisible(window.lbl_file_checksum)
    assert window.lbl_file_checksum.visibleRegion().contains(window.lbl_file_checksum.rect().center())
    window.progress.hide()
    window.main_scroll.verticalScrollBar().setValue(0)
    settle()


def check_opt_layout(window):
    assert window.pages.currentWidget() is window.opt_page
    assert window.btn_opt_page.text() == 'OPT 配置' and window.btn_main_page.text() == '主界面'
    assert window.btn_opt_page.isChecked() and not window.btn_main_page.isChecked()
    assert not any(widget.isVisible() for widget in (window.cmb_chip, window.data_summary, window.lbl_loaded_program,
                                                     window.btn_remote_image, window.btn_inject_program))
    assert window.lbl_opt_model.text().endswith(window.cmb_chip.currentText())
    assert window.chk_opt.isVisible() and window.btn_opt_reset.isVisible() and window.btn_opt_load.isVisible()
    assert bounds(window.opt_preview_row, window).bottom() < bounds(window.btn_opt_reset, window).top()
    assert bounds(window.chk_opt, window).bottom() < bounds(window.opt_scroll, window).top()
    assert window.opt_page.rect().contains(window.opt_scroll.geometry())
    groups = window.opt_content.findChildren(QGroupBox)
    previous_bottom = -1
    for group in groups:
        assert group.y() > previous_bottom
        previous_bottom = group.geometry().bottom()
        assert group.font().pointSize() == window.font().pointSize()
        option = QStyleOptionGroupBox()
        group.initStyleOption(option)
        title_rect = group.style().subControlRect(
            QStyle.CC_GroupBox, option, QStyle.SC_GroupBoxLabel, group)
        radio_columns = None
        for i in range(group.layout().count()):
            child = group.layout().itemAt(i).widget()
            if child is None:
                continue
            assert child.y() > title_rect.bottom(), group.title()
            assert group.rect().contains(child.geometry()), group.title()
            assert child.height() >= window.control_height
            if isinstance(child, QLabel):
                assert child.width() >= child.fontMetrics().horizontalAdvance(child.text())
            if isinstance(child, QRadioButton):
                assert child.width() >= child.minimumSizeHint().width(), (child.text(), child.width())
        for buttons in group.findChildren(QButtonGroup):
            left, right = sorted(buttons.buttons(), key=lambda b: b.x())
            columns = left.x(), right.x()
            assert left.geometry().right() < right.x()
            if radio_columns is None:
                radio_columns = columns
            assert columns == radio_columns, (group.title(), columns, radio_columns)

    bar = window.opt_scroll.verticalScrollBar()
    assert bar.maximum() > 0
    preview = window.lbl_opt_preview
    position = preview.mapTo(window, QPoint())
    bar.setValue(bar.maximum())
    settle()
    assert preview.mapTo(window, QPoint()) == position, 'OPT 预览不能随配置列表滚走'
    assert preview.visibleRegion().contains(preview.rect().center())
    assert window.lbl_rdp_state.visibleRegion().contains(window.lbl_rdp_state.rect().center())
    last = groups[-1]
    bottom = last.mapTo(window.opt_scroll.viewport(), last.rect().bottomLeft())
    assert bottom.y() < window.opt_scroll.viewport().height()
    field = window._opt_widgets['WRP0_bit0']
    before = bytes.fromhex(preview.text())
    assert field.visibleRegion().contains(field.rect().center())
    field.click()
    after = bytes.fromhex(preview.text())
    assert after == before[:-2] + bytes(value ^ 1 for value in before[-2:])
    assert bar.value() == bar.maximum() and preview.mapTo(window, QPoint()) == position
    field.click()
    assert bytes.fromhex(preview.text()) == before
    bar.setValue(0)


def check_rpo_wheel(window):
    combo = window._opt_widgets['RPO']
    bar = window.opt_scroll.verticalScrollBar()
    native = QApplication.platformName() == 'windows'
    for focused, index, delta in ((True, 0, -120), (False, 1, 120)):
        combo.setCurrentIndex(index)
        (combo if focused else window.btn_opt_load).setFocus()
        window.opt_scroll.ensureWidgetVisible(combo)
        pos = combo.rect().center()
        QTest.mouseMove(combo, pos)
        settle()
        assert combo.hasFocus() == focused
        before = bar.value()
        expected_bytes = window.lbl_opt_preview.text()
        if native:
            # sendEvent(widget, wheel) is non-spontaneous: Qt doesn't bubble it to its scroll area.
            import ctypes
            from ctypes import wintypes
            pointer = wintypes.POINT()
            user32 = ctypes.windll.user32
            assert user32.GetCursorPos(ctypes.byref(pointer))
            assert QApplication.widgetAt(combo.mapToGlobal(pos)) is combo
            xy = ((pointer.y & 0xffff) << 16) | (pointer.x & 0xffff)
            user32.SendMessageW(wintypes.HWND(int(window.winId())), 0x020A,  # WM_MOUSEWHEEL
                                wintypes.WPARAM((delta & 0xffff) << 16), wintypes.LPARAM(xy))
        else:
            event = QWheelEvent(QPointF(pos), QPointF(combo.mapToGlobal(pos)), QPoint(),
                                QPoint(0, delta), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
            QApplication.sendEvent(combo, event)
            assert not event.isAccepted()
        settle()
        assert combo.currentIndex() == index and window.lbl_opt_preview.text() == expected_bytes
        if native:
            assert (bar.value() - before) * delta < 0, (before, bar.value(), delta)
    combo.setCurrentIndex(combo.findData(127))


def check_brand_and_quota(window):
    assert window.windowTitle() == 'NX Writer'
    labels = [label.text() for label in window.banner.findChildren(QLabel)]
    assert 'NX Writer' in labels and not any('CMSIS' in text for text in labels)
    assert not window.windowIcon().pixmap(32, 32).isNull()
    assert [window.cmb_chip.itemText(i) for i in range(1, window.cmb_chip.count())] == ['NX32F001T', 'NX32F002TS', 'NX32F003TS']
    assert [window.cmb_chip.itemData(i, Qt.ToolTipRole) for i in (2, 3)] == ['28 引脚', '24 引脚']
    assert all('算法' not in w.text() for w in window.main_page.findChildren(QLabel))
    assert window.edit_image.validator().maximum == 99 and window.edit_image.value() == 0
    assert window.edit_image_desc.isEnabled()
    for slot in (0, 85, 99):
        window.edit_image.setValue(slot)
        assert window.edit_image.text() == str(slot)
        assert window.btn_inject_program.text() == f'下载到 {slot:03d} 号镜像'
    window.edit_image.setValue(0)
    assert not window.device.is_connected() and not hasattr(window, 'chk_quota')
    spin = window.spin_quota
    assert spin.isEnabled() and spin.value() == 100
    spin.selectAll()
    QTest.keyClicks(spin, '0')
    assert spin.value() == 1 and spin.text() == '1'
    spin.selectAll()
    QApplication.clipboard().setText('000')
    spin.paste()
    assert spin.value() == 1 and spin.text() == '1'
    spin.selectAll()
    QTest.keyClicks(spin, '123')
    QTest.keyClick(spin, Qt.Key_Return)
    assert spin.value() == 123
    for control, typed, maximum in ((spin, '100001', 100000), (window.edit_image, '101', 99)):
        control.selectAll()
        QTest.keyClicks(control, typed)
        assert control.value() == maximum and control.text() == str(maximum)
        control.selectAll()
        QApplication.clipboard().setText('9999999999999999999999')
        control.paste()
        assert control.value() == maximum and control.text() == str(maximum)
    assert window.btn_inject_program.text() == '下载到 099 号镜像'
    window.edit_image.setValue(0)
    note = window.edit_image_desc
    note.insert('汉' * 32)
    note.insert('多')
    assert note.text() == '汉' * 32
    note.clear()
    spin.clear()
    QTest.keyClick(spin, Qt.Key_Return)
    assert spin.value() == 100000 and spin.text() == '100000'


def check_preview(window):
    for word in window.current_chip['opt_words']:
        for field in word.get('fields', []):
            assert window._get_field_value(field['name']) == field['default']
            widget = window._opt_widgets[field['name']]
            before = window.lbl_opt_preview.text()
            if isinstance(widget, QComboBox) and widget.count() > 1:
                widget.setCurrentIndex((widget.currentIndex() + 1) % widget.count())
            elif isinstance(widget, QCheckBox):
                widget.click()
            elif isinstance(widget, QButtonGroup):
                next(b for b in widget.buttons() if not b.isChecked()).click()
            else:
                continue
            settle()
            assert window.lbl_opt_preview.text() != before, field['name']
            data = bytes.fromhex(window.lbl_opt_preview.text())
            assert all(a ^ b == 0xFF for a, b in zip(data[::2], data[1::2]))


def check_popup(combo, screenshots=None, name='popup'):
    combo.showPopup()
    settle()
    view = combo.view()
    target = (combo.currentIndex() + 1) % combo.count()
    index = combo.model().index(target, 0)
    view.scrollTo(index)
    QTest.mouseMove(view.viewport(), view.visualRect(index).center())
    settle()
    for state in (QPalette.Active, QPalette.Inactive):
        palette = view.palette()
        assert palette.color(state, QPalette.Highlight).name() == '#2677bd'
        assert palette.color(state, QPalette.HighlightedText).name() == '#ffffff'
    if screenshots:
        assert view.window().grab().save(str(screenshots / f'{name}.png'))
    QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=view.visualRect(index).center())
    settle()
    assert combo.currentIndex() == target
    combo.showPopup()
    settle()
    QTest.keyClick(combo.view(), Qt.Key_Up if target else Qt.Key_Down)
    QTest.keyClick(combo.view(), Qt.Key_Return)
    settle()
    assert combo.currentIndex() == (target - 1 if target else 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--screenshots', type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    configure_high_dpi()
    app = QApplication([])
    app.setStyle('Fusion')
    # Reproduce a large system font instead of relying on a friendly default.
    app.setFont(QFont('SimSun', 18))
    with patch('daplink_manager.usb.core.find', side_effect=AssertionError('unexpected USB access')) as find:
        run_checks(app, args.screenshots)
        find.assert_not_called()


def run_checks(app, screenshots):
    window = DAPLinkManager(auto_connect=False)
    window.show()
    window.activateWindow()
    # Let the initial work-area fit finish before testing explicit window sizes.
    QTest.qWait(120)
    try:
        check_brand_and_quota(window)
        models = window.opt_config.get_chip_models()
        sizes = ((640, 430), (900, 600), (1000, 650), (1280, 800))
        for width, height in sizes:
            window.resize(width, height)
            for model in models:
                window.cmb_chip.setCurrentIndex(window.cmb_chip.findData(model))
                assert window.current_model == model and window.current_chip == window.opt_config.get_chip(model)
                settle()
                assert window.width() == width and window.height() == height
                check_main_layout(window)
                open_opt = window.toolbar.widgetForAction(window.btn_opt_page)
                open_main = window.toolbar.widgetForAction(window.btn_main_page)
                header = window.banner.geometry(), window.toolbar.geometry()
                open_main.click()
                assert window.pages.currentWidget() is window.main_page and open_main.isChecked()
                open_opt.click()
                open_opt.click()  # Clicking the active page does not deselect it or return home.
                settle()
                assert open_opt.isChecked() and not open_main.isChecked()
                assert header == (window.banner.geometry(), window.toolbar.geometry())
                check_opt_layout(window)
                if width == 1000:
                    check_rpo_wheel(window)
                    check_preview(window)
                    window.btn_opt_reset.click()
                    settle()
                    if screenshots:
                        window.grab().save(str(screenshots / f'{model}-opt.png'))
                    combo = window._opt_widgets['RPO']
                    window.opt_scroll.ensureWidgetVisible(combo)
                    settle()
                    check_popup(combo, screenshots, f'{model}-opt-popup')
                    window.btn_opt_reset.click()
                open_main.click()
                settle()
                assert window.pages.currentWidget() is window.main_page and window.cmb_chip.isVisible()
                assert open_main.isChecked() and not open_opt.isChecked()
                assert header == (window.banner.geometry(), window.toolbar.geometry())
                if screenshots and width == 1000:
                    window.grab().save(str(screenshots / f'{model}-main.png'))
        window.cmb_chip.setCurrentIndex(1)
        settle()
        check_popup(window.cmb_chip, screenshots, 'chip-popup')
        window.cmb_chip.setCurrentIndex(0)
        settle()
        assert not window._opt_widgets
        assert not window.lbl_opt_preview.isVisible() and not window.lbl_opt_preview.text()
        assert not window.btn_opt_page.isEnabled() and window.btn_main_page.isChecked()
        assert not window.device.is_connected()
        print(f'PASS {len(models)} chips x {len(sizes)} window sizes; main row order, bottom actions, shared header and toolbar')
        print('PASS dedicated OPT page, pinned preview, last register, defaults and chip switching')
        print('PASS chip/OPT popup colors, mouse selection and keyboard navigation')
        print('PASS RPO wheel safety, no file browser, default slot 000, radio columns and offline quota')
        print(f'Qt platform: {app.platformName()}, device pixel ratio: {window.devicePixelRatioF()}')
        if screenshots:
            print(f'Screenshots: {screenshots}')
    finally:
        window.close()


if __name__ == '__main__':
    main()
