"""M2: the longest time the window ignores input during ordinary browsing.

    stall.py labelled|unlabelled

A timer ticks every few milliseconds in the running event loop; the longest gap
between two ticks is how long the window was frozen. The fit workers are started
as the app starts them after an import, and every compound is visited cold.
"""

from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TICK_MS = 5
# Long enough for the app's own look-ahead to start, as when a user reads a plot.
DWELL_MS = 400


def main() -> None:
    from conftest import CASES, cached_db
    from PySide6.QtCore import QEventLoop, Qt, QTimer
    from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
    from test_plot import _clear_fit_caches, _make_window

    from manic.processors import rust_fitter
    from manic.processors.fit_prefetch import start_pool

    assert rust_fitter.is_available(), "build the Rust fitter first"
    case = CASES[sys.argv[1]]
    cached_db(case)
    app = QApplication([])
    # matplotlib's Qt backend refuses to load before the QApplication exists.
    from manic.ui.detailed_plot_dialog import DetailedPlotDialog

    start_pool()
    _clear_fit_caches()
    window, names, samples = _make_window(case, app)
    window.compound_data_loaded = window.cdf_data_loaded = True
    failures: list[str] = []
    details: list[bool] = []

    def report(kind, exc, tb):
        failures.append(f"{kind.__name__}: {exc}")
        sys.__excepthook__(kind, exc, tb)

    sys.excepthook = report

    def show_details(dialog):
        dialog.show()
        app.processEvents()
        details.append(all(getattr(dialog, part) for part in ("eic_data", "tic_data", "ms_data")))
        dialog.close()
        return QDialog.Rejected

    DetailedPlotDialog.exec = show_details
    QMessageBox.exec = lambda box: failures.append(f"message box: {box.text()}")
    QMessageBox.warning = lambda _parent, title, text, *a: failures.append(f"{title}: {text}")

    last = [time.perf_counter()]
    longest = [0.0]

    def tick():
        now = time.perf_counter()
        longest[0] = max(longest[0], (now - last[0]) * 1000)
        last[0] = now

    timer = QTimer()
    timer.setTimerType(Qt.PreciseTimer)
    timer.setInterval(TICK_MS)
    timer.timeout.connect(tick)
    timer.start()

    def shows(compound, count):
        """What must be on screen after a step; drawing may finish after the click."""

        def check():
            view = window.graph_view
            assert view.get_current_compound() == compound and len(view._current_plots) == count
            assert all(any(s.isVisible() for s in plot.chart().series()) for plot in view._current_plots)
            assert len(window.summary.total_abundance._current_abundances) == count

        return check

    def stall_ms(action, check) -> float:
        """Longest gap from the click until the result is drawn and the app has dwelt."""
        loop = QEventLoop()
        QTimer.singleShot(50, loop.quit)
        loop.exec()
        longest[0] = 0.0
        QTimer.singleShot(0, action)
        QTimer.singleShot(DWELL_MS, loop.quit)
        loop.exec()
        for left in range(200, -1, -1):
            try:
                check()
                break
            except (AssertionError, TypeError, AttributeError):
                if not left:
                    raise
            QTimer.singleShot(50, loop.quit)
            loop.exec()
        tick()
        assert not failures, failures
        return longest[0]

    def selected():
        # The samples shown before are still selected, and a click on one takes it out.
        assert set(window.graph_view.get_selected_samples()) == set(third) - {samples[0]}

    def detailed():
        assert details == [True]

    stalls = {}
    for row, name in enumerate(names[1:], start=1):
        stalls[f"open {name}"] = stall_ms(lambda row=row: window.toolbar.compound_list.setCurrentRow(row), shows(name, len(samples)))
    third = samples[: len(samples) // 3]
    stalls["show some samples"] = stall_ms(lambda: window.focus_on_samples(third), shows(names[-1], len(third)))
    stalls["show all samples"] = stall_ms(window.show_all_samples, shows(names[-1], len(samples)))
    stalls["select a tile"] = stall_ms(
        lambda: window.graph_view._on_plot_clicked(window.graph_view._current_plots[0]), selected
    )
    stalls["detail view"] = stall_ms(
        lambda: window.graph_view._show_detailed_view(window.graph_view.get_current_compound(), samples[0]), detailed
    )
    slowest = sorted(stalls, key=stalls.get, reverse=True)
    print("RESULT " + json.dumps({
        "longest_ms": round(stalls[slowest[0]], 1),
        "slowest": {name: round(stalls[name], 1) for name in slowest[:5]},
        "navigations": len(names) - 1,
        "median_navigation_ms": round(statistics.median(v for k, v in stalls.items() if k.startswith("open ")), 1),
    }))
    window._skip_close_guard = True
    window.close()


if __name__ == "__main__":  # the fit workers import this file again
    main()
