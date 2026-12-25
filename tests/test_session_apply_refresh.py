import zlib

import numpy as np
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QLineEdit

from conftest import _gaussian, _make_window
from manic.io.compound_reader import read_compound_with_session
from manic.models import database
from manic.validation.peak_verdict import PeakVerdict

SAMPLES = ["S1", "S2"]


def _seed(compounds):
    # Centred on the tR with rt_window 0.5, as extraction stores it, so an offset edit needs no re-extraction.
    time = np.linspace(4.5, 5.5, 201)
    peak = _gaussian(time, 5.0, 0.03, 1e5)
    with database.get_connection() as conn:
        for compound in compounds:
            conn.execute(
                "INSERT INTO compounds (compound_name, retention_time, loffset, "
                "roffset, mass0, label_atoms, deconvolution_level) "
                "VALUES (?, 5.0, 0.1, 0.1, 100.0, 0, 'off')",
                (compound,),
            )
            for sample in SAMPLES:
                conn.execute(
                    "INSERT OR IGNORE INTO samples (sample_name, file_name) "
                    "VALUES (?, ?)",
                    (sample, f"/fake/{sample}.cdf"),
                )
                conn.execute(
                    "INSERT INTO eic (sample_name, compound_name, x_axis, y_axis, "
                    "rt_window, extraction_rt) VALUES (?, ?, ?, ?, 0.5, 5.0)",
                    (
                        sample,
                        compound,
                        zlib.compress(time.tobytes()),
                        zlib.compress(peak.tobytes()),
                    ),
                )


def _window(monkeypatch, compounds):
    window = _make_window(monkeypatch)
    window.compound_data_loaded = window.cdf_data_loaded = True
    window.toolbar.update_sample_list(SAMPLES)
    window.toolbar.update_compound_list(compounds, compounds[0])
    return window


def _drain_events():
    loop = QEventLoop()
    QTimer.singleShot(250, loop.quit)
    loop.exec()


def _apply_loffset(window, loffset):
    integration = window.toolbar.integration
    integration.findChild(QLineEdit, "lo_input").setText(loffset)
    integration.apply_button.click()


def test_apply_then_compound_switch_edits_only_shown_compound(qapp, monkeypatch):
    _seed(["A", "B"])
    window = _window(monkeypatch, ["A", "B"])

    _apply_loffset(window, "0.2")
    window.toolbar.update_compound_list(["A", "B"], "B")
    _drain_events()
    _apply_loffset(window, "0.3")

    loffset = {c: read_compound_with_session(c, "S1").loffset for c in "AB"}
    assert loffset == {"A": 0.2, "B": 0.3}


def test_apply_refreshes_fields_and_charts_once(qapp, monkeypatch):
    _seed(["A"])
    window = _window(monkeypatch, ["A"])
    calls = []
    integration = window.toolbar.integration
    populate = integration.populate_fields_from_plots
    refresh_charts = window._refresh_mode_charts
    monkeypatch.setattr(
        integration,
        "populate_fields_from_plots",
        lambda *a, **k: calls.append("fields") or populate(*a, **k),
    )
    monkeypatch.setattr(
        window,
        "_refresh_mode_charts",
        lambda *a, **k: calls.append("charts") or refresh_charts(*a, **k),
    )

    _apply_loffset(window, "0.2")
    _drain_events()

    assert sorted(calls) == ["charts", "fields"]


def test_an_edit_keeps_only_results_that_still_hold(qapp, monkeypatch):
    """An edit of S2 redraws S2 alone, and S1 too once anything behind S1 has changed."""
    _seed(["A", "Std"])
    window = _window(monkeypatch, ["A", "Std"])
    window.toolbar.on_internal_standard_selected("Std")
    grid = window.graph_view
    replotted = []
    plot_compound = grid.plot_compound
    monkeypatch.setattr(
        grid,
        "plot_compound",
        lambda *a, unchanged=(), **k: replotted.append(set(SAMPLES) - set(unchanged))
        or plot_compound(*a, unchanged=unchanged, **k),
    )

    def edit_s2(loffset):
        replotted.clear()
        grid.select_samples(["S2"])
        _apply_loffset(window, loffset)
        return replotted[0]

    def shown():
        return (
            window.summary.total_abundance._current_abundances.tolist(),
            dict(grid._last_validation_data),
            [
                [(p.x(), p.y()) for s in plot.chart().series() if s.isVisible() for p in s.points()]
                for plot in grid._current_plots
            ],
        )

    def assert_as_a_full_plot():
        kept = shown()
        window.on_plot_button("A", SAMPLES)
        assert kept == shown()

    window.on_plot_button("A", SAMPLES)
    assert edit_s2("0.03") == {"S2"}
    assert_as_a_full_plot()

    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO session_activity (compound_name, sample_name, retention_time, "
            "loffset, roffset) VALUES ('A', 'S1', 5.0, 0.01, 0.01)"
        )
    assert edit_s2("0.04") == {"S1", "S2"}
    assert_as_a_full_plot()

    # Extraction writes a new row: first for A in S1, then for the standard in S1.
    for compound, factor, redrawn in (("A", 1e3, {"S1", "S2"}), ("Std", 1e6, {"S2"})):
        before = shown()
        with database.get_connection() as conn:
            x_axis, y_axis = conn.execute(
                "SELECT x_axis, y_axis FROM eic WHERE compound_name = ? AND sample_name = 'S1'",
                (compound,),
            ).fetchone()
            louder = np.frombuffer(zlib.decompress(y_axis)) * factor
            conn.execute(
                "DELETE FROM eic WHERE compound_name = ? AND sample_name = 'S1'", (compound,)
            )
            conn.execute(
                "INSERT INTO eic (sample_name, compound_name, x_axis, y_axis, rt_window, "
                "extraction_rt) VALUES ('S1', ?, ?, ?, 0.5, 5.0)",
                (compound, x_axis, zlib.compress(louder.tobytes())),
            )
        assert edit_s2("0.05" if compound == "A" else "0.06") == redrawn
        assert shown() != before
        if compound == "Std":
            assert grid._last_validation_data["S1"] is PeakVerdict.FAIL
        assert_as_a_full_plot()

    grid.set_use_corrected(True)
    assert edit_s2("0.07") == set(SAMPLES)
