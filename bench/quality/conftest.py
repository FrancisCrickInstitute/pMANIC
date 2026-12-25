"""Shared set-up for the quality checks run by scripts/quality_eval.py.

Every check starts from an empty database and empty settings, uses only synthetic
data, and reports what it found as ``faults``: one line per fault, kept in the
scorecard. A check fails when it has any.
"""

from __future__ import annotations

import sys

import pytest
from PySide6.QtCore import QEvent, QSettings
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
from test_window import boxes  # noqa: F401  (fixture)

from manic.io.compounds_import import import_compound_excel
from manic.io.demo_dataset import generate_demo_dataset
from manic.io.eic_importer import import_eics
from manic.models import database
from manic.models.analysis import AnalysisContext, AnalysisMode
from manic.processors import rust_fitter
from manic.ui.main_window import MainWindow

MODES = [AnalysisMode.LABELLED, AnalysisMode.UNLABELLED]


def pytest_configure():
    assert rust_fitter.is_available(), "build the Rust fitter first: scripts/build_rust_fitter.sh"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_FILE", tmp_path / "manic.db")
    monkeypatch.setattr(MainWindow, "_check_for_updates", lambda self: None)
    database.init_db()
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path / "settings"))
    QSettings().clear()
    yield
    database._close_cached_connection()


@pytest.fixture
def faults(record_property):
    """Append one line per fault; the check fails at the end if there are any."""
    found: list[str] = []
    yield found
    for fault in found:
        record_property("fault", fault)
    assert not found, f"{len(found)} fault(s):\n" + "\n".join(found[:20])


@pytest.fixture
def uncaught(monkeypatch, faults):
    """Exceptions that escape a Qt slot reach sys.excepthook, not the test."""
    monkeypatch.setattr(
        sys, "excepthook", lambda kind, exc, _tb: faults.append(f"unhandled {kind.__name__}: {exc}")
    )
    # Qt's own boxes would wait for a click for ever.
    for kind in ("warning", "critical", "information", "question"):
        monkeypatch.setattr(QMessageBox, kind, lambda _parent, title, text, *a: faults.append(f"{title}: {text}"))


@pytest.fixture
def files(monkeypatch):
    """Answers for the next file pickers: set files['save'] and files['open']."""
    chosen: dict[str, str] = {}
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (chosen["save"], ""))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (chosen["open"], ""))
    return chosen


@pytest.fixture
def open_window(qapp):
    windows = []

    def make(mode: AnalysisMode) -> MainWindow:
        window = MainWindow(AnalysisContext(mode))
        window._skip_close_guard = True
        windows.append(window)
        window.resize(1600, 1000)
        window.show()
        qapp.processEvents()
        return window

    yield make
    for window in windows:
        # A check that failed midway may have left a thread, which Qt aborts on.
        settle(window)
        window.close()
        window.deleteLater()
    qapp.sendPostedEvents(None, QEvent.DeferredDelete)


def settle(window, timeout_s: float = 120.0) -> None:
    """Run the event loop until no import, reload or export is left."""
    import time

    end = time.monotonic() + timeout_s
    quiet = 0
    while quiet < 5:
        QApplication.processEvents()
        quiet = 0 if window._running_background_thread() else quiet + 1
        assert time.monotonic() < end, "a background job never finished"
        time.sleep(0.002)


def import_demo(mode: AnalysisMode):
    """The app's own four-sample demo data, imported without a window."""
    demo = generate_demo_dataset(mode)
    import_compound_excel(demo.compound_list, mode)
    import_eics(demo.directory)
    return demo


def table(sql: str) -> list[tuple]:
    with database.get_connection() as conn:
        return [tuple(row) for row in conn.execute(sql)]


def load_demo(window) -> None:
    """File > Load Demo Dataset, then close the checklist it opens."""
    window.load_demo_dataset()
    settle(window)
    assert window.cdf_data_loaded, "the demo dataset did not load"
    window._post_load_checklist.close()
    settle(window)
