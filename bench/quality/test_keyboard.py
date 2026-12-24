"""M10: every control a user can click can be reached from the keyboard.

Tab is pressed for real until the focus comes round. A control that Tab skips
still counts as reached when arrow keys move to it inside its group, or when a
menu action does the same.
"""

from __future__ import annotations

import pytest
from conftest import MODES, load_demo
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QLineEdit,
    QListWidget,
    QMenu,
    QPlainTextEdit,
    QTextEdit,
    QWidget,
)

from manic.io.demo_dataset import DEMO_SAMPLES
from manic.ui.add_compound_dialog import AddCompoundDialog
from manic.ui.analysis_mode_dialog import AnalysisModeDialog
from manic.ui.export_options_dialog import ExportOptionsDialog
from manic.ui.update_old_data_dialog import UpdateOldDataDialog

CONTROLS = (QAbstractButton, QAbstractItemView, QAbstractSpinBox, QComboBox, QLineEdit, QPlainTextEdit, QTextEdit)


def _name(widget) -> str:
    text = widget.text() if hasattr(widget, "text") else ""
    return f"{type(widget).__name__}({widget.objectName() or text or widget.toolTip()!r})"


def _tab_stops(top: QWidget) -> set[QWidget]:
    stops: list[QWidget] = []
    top.activateWindow()
    QApplication.processEvents()
    for _ in range(400):
        QTest.keyClick(QApplication.focusWidget() or top, Qt.Key_Tab)
        QApplication.processEvents()
        focus = QApplication.focusWidget()
        if focus is None or (stops and focus is stops[0]):
            break
        if focus not in stops:
            stops.append(focus)
    return set(stops)


def _menu_texts(window) -> set[str]:
    texts = set()
    bar = window.menuBar() if hasattr(window, "menuBar") else None
    menus = bar.findChildren(QMenu) if bar else []
    for menu in menus:
        texts |= {a.text().replace("&", "").rstrip(".…") for a in menu.actions() if a.text()}
    return texts


def _inside_control(widget, top) -> bool:
    parent = widget.parentWidget()
    while parent is not None and parent is not top:
        if isinstance(parent, CONTROLS):
            return True
        parent = parent.parentWidget()
    return False


def unreachable(top: QWidget) -> list[str]:
    stops = _tab_stops(top)
    assert stops, f"Tab moved nothing in {type(top).__name__}"
    menu = _menu_texts(top)
    lost = []
    for widget in top.findChildren(QWidget):
        if not isinstance(widget, CONTROLS) or not widget.isVisibleTo(top) or not widget.isEnabledTo(top):
            continue
        if _inside_control(widget, top) or widget in stops or widget.window() is not top:
            continue
        if isinstance(widget, QAbstractButton):
            siblings = widget.group().buttons() if widget.group() else [
                b for b in widget.parentWidget().findChildren(type(widget)) if b.autoExclusive()
            ]
            if (widget.autoExclusive() or widget.group()) and stops & set(siblings):
                continue
            hint = widget.toolTip().split("\n")[0].split(" (")[0]
            if {widget.text().replace("&", "").rstrip(".…"), hint} & menu:
                continue
        # A display that ignores the mouse too is not a control.
        if widget.testAttribute(Qt.WA_TransparentForMouseEvents):
            continue
        if isinstance(widget, (QTextEdit, QPlainTextEdit)) and widget.isReadOnly():
            continue
        lost.append(_name(widget))
    return lost


@pytest.mark.parametrize("mode", MODES, ids=str)
def test_every_control_is_reachable(mode, open_window, boxes, monkeypatch, faults, uncaught):
    window = open_window(mode)
    faults.extend(f"start page: {name}" for name in unreachable(window))

    load_demo(window)
    window.toolbar.samples_section.set_expanded(True)
    QApplication.processEvents()
    assert window.toolbar.integration.apply_button.isVisible()
    faults.extend(f"grid: {name}" for name in unreachable(window))
    window.graph_view.edit_note(window.graph_view._current_plots[0])
    QApplication.processEvents()
    faults.extend(f"grid with the note editor: {name}" for name in unreachable(window))
    window.graph_view.close_note_editor()

    window.open_settings_window()
    settings = window.settings_window
    pages = settings.findChild(QListWidget)
    for row in range(pages.count()):
        if pages.item(row).flags() & Qt.ItemIsEnabled:
            pages.setCurrentRow(row)
            QApplication.processEvents()
            faults.extend(f"settings, {pages.item(row).text()}: {name}" for name in unreachable(settings))
    settings.close()

    opened = set()

    def check_dialog(dialog):
        opened.add(type(dialog).__name__)
        dialog.show()
        QApplication.processEvents()
        faults.extend(f"{type(dialog).__name__}: {name}" for name in unreachable(dialog))
        dialog.close()
        return QDialog.Rejected

    monkeypatch.setattr(QDialog, "exec", check_dialog)
    ExportOptionsDialog(False, mode is MODES[0], window).exec()
    AnalysisModeDialog().exec()
    UpdateOldDataDialog(window).exec()
    monkeypatch.setattr(AddCompoundDialog, "exec", check_dialog)
    window.show_add_compound_dialog()
    window.graph_view._show_detailed_view(window.selected_compound_name(), DEMO_SAMPLES[0])
    window.summary.total_abundance._show_popup_chart()
    window.show_post_load_checklist()
    checklist = window._post_load_checklist
    faults.extend(f"checklist: {name}" for name in unreachable(checklist))
    checklist.close()
    expected = {"ExportOptionsDialog", "AnalysisModeDialog", "UpdateOldDataDialog", "AddCompoundDialog",
                "DetailedPlotDialog", "ChartPopupDialog"}
    if opened != expected:
        faults.append(f"opened {sorted(opened)}, not {sorted(expected)}")
