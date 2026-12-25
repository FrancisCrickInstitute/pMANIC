import zlib

import numpy as np
import pytest
from PySide6.QtCore import QMetaObject, QPoint, Qt
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from conftest import _gaussian, _make_window
from manic.models import database
from manic.ui.compound_list_widget import CompoundListWidget
from manic.ui.integration_window_widget import IntegrationWindow
from manic.ui.main_window import MainWindow


HANDLERS = (
    (IntegrationWindow, "_on_regenerate_clicked"),
    (CompoundListWidget, "_show_context_menu"),
    (MainWindow, "export_data"),
    (MainWindow, "new_analysis_session"),
    (MainWindow, "closeEvent"),
)


@pytest.fixture
def acted_on():
    """Per handler called: the compound plotted, and the one the Peak window edits."""
    return {}


@pytest.fixture
def window(qapp, monkeypatch, acted_on):
    """A shown window with compounds A to D in two samples, A on screen."""
    time = np.linspace(4.0, 6.0, 201)
    eic = zlib.compress(_gaussian(time, 5.0, 0.03, 1e5).tobytes())
    with database.get_connection() as conn:
        for sample in ("S1", "S2"):
            conn.execute("INSERT INTO samples (sample_name) VALUES (?)", (sample,))
        for name in "ABCD":
            conn.execute(
                "INSERT INTO compounds (compound_name, retention_time, loffset, roffset, "
                "mass0, label_atoms) VALUES (?, 5.0, 0.1, 0.1, 100.0, 0)",
                (name,),
            )
            for sample in ("S1", "S2"):
                conn.execute(
                    "INSERT INTO eic (sample_name, compound_name, x_axis, y_axis, rt_window, "
                    "extraction_rt) VALUES (?, ?, ?, ?, 1.0, 5.0)",
                    (sample, name, zlib.compress(time.tobytes()), eic),
                )
    for owner, name in HANDLERS:
        monkeypatch.setattr(
            owner,
            name,
            lambda *_args, name=name: acted_on.setdefault(
                name,
                (
                    window.graph_view.get_current_compound(),
                    window.toolbar.integration._current_compound,
                ),
            ),
        )
    window = _make_window(monkeypatch)
    window.toolbar.update_label_colours(True, True)
    window.cdf_data_loaded = window.compound_data_loaded = True
    window._update_menu_states()
    window.toolbar.update_sample_list(["S1", "S2"])
    window.toolbar.update_compound_list(list("ABCD"), "A")
    window.resize(1600, 1000)
    window.show()
    window.activateWindow()
    assert QTest.qWaitForWindowActive(window)
    window.toolbar.compound_list.setFocus()
    yield window
    window.close()


def _press_down(window, times=1):
    for _ in range(times):
        QTest.keyClick(window.toolbar.compound_list, Qt.Key_Down)
    # Without a waiting plot the next input would prove nothing.
    assert window.graph_view.get_current_compound() == "A"


def _compounds_in(table):
    with database.get_connection() as conn:
        return {row[0] for row in conn.execute(f"SELECT compound_name FROM {table}")}


def test_queued_steps_plot_only_the_last_compound(window, qapp, monkeypatch):
    plotted = []
    plot = window.graph_view.plot_compound
    monkeypatch.setattr(
        window.graph_view, "plot_compound", lambda name, *a, **k: (plotted.append(name), plot(name, *a, **k))
    )

    _press_down(window, times=3)
    qapp.processEvents()

    assert plotted == ["D"]
    assert window.toolbar.integration._current_compound == "D"


def _right_click(window):
    viewport = window.toolbar.compound_list.viewport()
    here = QPoint(5, 5)
    event = QContextMenuEvent(QContextMenuEvent.Mouse, here, viewport.mapToGlobal(here))
    QApplication.sendEvent(viewport, event)


@pytest.mark.parametrize(
    "act, handler",
    [
        (
            lambda w: QTest.mouseClick(w.toolbar.integration.regenerate_button, Qt.LeftButton),
            "_on_regenerate_clicked",
        ),
        (_right_click, "_show_context_menu"),
        (
            lambda w: QTest.keyClick(w.toolbar.compound_list, Qt.Key_E, Qt.ControlModifier),
            "export_data",
        ),
        (
            lambda w: QMetaObject.invokeMethod(
                w.new_session_action, "trigger", Qt.QueuedConnection
            ),
            "new_analysis_session",
        ),
        (lambda w: w.close(), "closeEvent"),
    ],
    ids=["regenerate", "delete menu", "export", "native menu", "close"],
)
def test_input_right_after_a_step_finds_its_compound_plotted(window, qapp, acted_on, act, handler):
    _press_down(window)
    act(window)
    qapp.sendPostedEvents(window.new_session_action)

    assert acted_on[handler] == ("B", "B")


def test_apply_right_after_a_step_edits_the_compound_stepped_to(window):
    _press_down(window)
    QTest.mouseClick(window.toolbar.integration.apply_button, Qt.LeftButton)

    assert _compounds_in("session_activity") == {"B"}


def test_review_key_right_after_a_step_marks_the_compound_stepped_to(window):
    window.graph_view.select_samples(["S1"])
    window.graph_view._focus_on(0)
    window.toolbar.compound_list.setFocus()
    _press_down(window)
    QTest.keyClick(window.toolbar.compound_list, Qt.Key_B)

    assert _compounds_in("peak_review") == {"B"}


def test_reading_the_selected_compound_plots_it_first(window):
    _press_down(window)

    assert window.selected_compound_name() == "B"
    assert window.graph_view.get_current_compound() == "B"
