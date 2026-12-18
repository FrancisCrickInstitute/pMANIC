"""Tracer purity is a setting, 99% by default, that reaches every natural-isotope correction."""

import json
import zlib

import numpy as np
import openpyxl
import pytest
from conftest import _make_window
from test_labelled_export_fills import _cells_for, _insert_compound, _insert_eic
from test_mass_tolerance_record import _import

from manic.io.changelog_writer import generate_changelog
from manic.io.compound_reader import Compound
from manic.io.data_exporter import DataExporter
from manic.io.data_provider import DataProvider, _integrate_task
from manic.io.eic_reader import EIC
from manic.io.in_memory_provider import InMemoryDataProvider
from manic.io.legacy_rebuild import rebuild_export_from_files
from manic.models import database, session_export
from manic.models.analysis import AnalysisMode
from manic.processors.display_deconvolution import integrated_display_areas, plot_display
from manic.processors.eic_correction_manager import (
    ensure_corrections_for_export,
    make_area_corrector,
    make_time_series_corrector,
    uncorrectable_reason,
)
from manic.processors.natural_abundance_correction import (
    DEFAULT_TRACER_PURITY,
    NaturalAbundanceCorrector,
)
from manic.ui.isotopologue_ratio_widget import IsotopologueRatioWidget
from manic.utils.workers import ExportWorker

TRUTH = np.array([300.0, 700.0])
TIME = [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0]
TRACES = [[0, 2, 10, 2, 0, 0, 0], [0, 1, 4, 1, 0, 0, 0]]
C1 = Compound(
    compound_name="Target", retention_time=1.0, loffset=0.6, roffset=0.6,
    label_atoms=1, mass0=100.0, formula="C1", label_type="C",
    deconvolution_level="off", baseline_correction=0,
)


def _c1_measured(truth, purity):
    """The forward model written out by hand: one carbon, and it is the labelled one."""
    return np.array(
        [
            0.9893 * truth[0] + (1.0 - purity) * truth[1],
            0.0107 * truth[0] + purity * truth[1],
        ]
    )


def _c1_corrected(raw, purity):
    return NaturalAbundanceCorrector(purity).correct_areas(raw, "C1", "C", 1)


def _insert_target():
    _insert_compound("Target", 1.0, 100.0)
    _insert_eic("S1", "Target", TIME, TRACES)


def test_default_purity_gives_the_previous_hardcoded_matrix_exactly():
    corrector = NaturalAbundanceCorrector()
    assert corrector.tracer_purity == DEFAULT_TRACER_PURITY == 0.99
    formula, _ = corrector.calculate_derivative_formula("C6H12O6", tbdms=2, meox=1)
    hardcoded = corrector.build_correction_matrix(
        formula, "C", 6, label_purity=np.array([0.01, 0.99])
    )
    # Bit for bit: 1.0 - 0.99 is not the float 0.01, and no exported value may move.
    assert np.array_equal(corrector.build_correction_matrix(formula, "C", 6), hardcoded)


@pytest.mark.parametrize("purity", [0.95, 1.0])
def test_correction_recovers_truth_only_at_the_tracer_purity(purity):
    measured = _c1_measured(TRUTH, purity)
    np.testing.assert_allclose(_c1_corrected(measured, purity), TRUTH, rtol=1e-12)
    assert not np.allclose(_c1_corrected(measured, DEFAULT_TRACER_PURITY), TRUTH, rtol=1e-4)


@pytest.mark.parametrize("purity", [0.49, 1.01, -0.99, float("nan"), True, False])
def test_purity_outside_the_range_is_refused(empty_db, purity):
    with pytest.raises(ValueError, match="tracer purity"):
        NaturalAbundanceCorrector(purity)
    with pytest.raises(ValueError, match="tracer purity"):
        DataProvider(tracer_purity=purity)
    with pytest.raises(ValueError, match="tracer purity"):
        DataExporter().set_tracer_purity(purity)
    with pytest.raises(ValueError, match="tracer purity"):
        InMemoryDataProvider([], [], {}, tracer_purity=purity)


def test_matrix_cache_is_keyed_by_purity():
    measured = _c1_measured(TRUTH, 0.95)
    corrector = NaturalAbundanceCorrector()
    at_default = corrector.correct_areas(measured, "C1", "C", 1)
    corrector.tracer_purity = 0.95
    np.testing.assert_allclose(corrector.correct_areas(measured, "C1", "C", 1), TRUTH)
    corrector.tracer_purity = DEFAULT_TRACER_PURITY
    assert np.array_equal(corrector.correct_areas(measured, "C1", "C", 1), at_default)


def test_data_provider_drops_cached_areas_when_purity_changes(empty_db):
    _insert_target()
    provider = DataProvider()
    targeted_99 = provider.get_compound_areas("S1", "Target")
    bulk_99 = provider.load_bulk_sample_data()["S1"]["Target"]
    raw = provider.get_sample_raw_data("S1")["Target"]
    assert targeted_99 == bulk_99 == pytest.approx(_c1_corrected(raw, 0.99))

    provider.set_tracer_purity(0.95)
    expected = _c1_corrected(raw, 0.95)
    assert not np.allclose(expected, bulk_99, rtol=1e-4)
    assert provider.get_compound_areas("S1", "Target") == pytest.approx(expected)
    assert provider.load_bulk_sample_data()["S1"]["Target"] == pytest.approx(expected)
    assert provider.get_sample_raw_data("S1")["Target"] == raw
    assert DataProvider(tracer_purity=0.95).get_compound_areas(
        "S1", "Target"
    ) == pytest.approx(expected)


def test_pool_worker_follows_the_purity_of_each_task():
    """One provider per worker process outlives an export, so it must not keep a purity."""
    row = {
        "sample_name": "S1", "compound_name": "Target",
        "x_axis": zlib.compress(np.asarray(TIME).tobytes()),
        "baseline_correction": 0, "label_atoms": 1, "retention_time": 1.0,
        "loffset": 0.6, "roffset": 0.6, "formula": "C1", "label_type": "C",
        "tbdms": 0, "meox": 0, "me": 0, "deconvolution_level": "off",
        "deconvolution_fit_type": "auto", "deconvolution_noise_gate": "balanced",
        "channel_count": 2, "has_quantifier": 0,
    }
    task = (row, zlib.compress(np.asarray(TRACES, dtype=np.float64).tobytes()))
    for purity in (0.95, 0.99, 0.95):
        _, _, raw, corrected, _ = _integrate_task((False, purity, task))
        assert corrected == pytest.approx(_c1_corrected(raw, purity))


def test_in_memory_provider_corrects_at_its_purity():
    compounds = [{"compound_name": "Target", "label_atoms": 1, "formula": "C1"}]
    raw = {"S1": {"Target": list(_c1_measured(TRUTH, 0.95))}}
    at_95 = InMemoryDataProvider(compounds, ["S1"], raw, tracer_purity=0.95)
    assert at_95.get_sample_corrected_data("S1")["Target"] == pytest.approx(list(TRUTH))
    default = InMemoryDataProvider(compounds, ["S1"], raw)
    assert default.get_sample_corrected_data("S1")["Target"] == pytest.approx(
        _c1_corrected(raw["S1"]["Target"], 0.99)
    )


def test_export_and_changelog_use_the_exporter_purity(empty_db, tmp_path):
    _insert_target()
    corrected = {}
    for purity, changelog_line in ((None, "99%"), (0.985, "98.5%")):
        out = tmp_path / changelog_line / "export.xlsx"
        out.parent.mkdir()
        exporter = DataExporter(AnalysisMode.LABELLED)
        if purity is not None:
            exporter.set_tracer_purity(purity)
        assert exporter.export_to_excel(str(out))

        workbook = openpyxl.load_workbook(out, data_only=True)
        raw = [c.value for c in _cells_for(workbook["Raw Values"], "S1", "Target")]
        corrected[changelog_line] = [
            c.value for c in _cells_for(workbook["Corrected Values"], "S1", "Target")
        ]
        assert corrected[changelog_line] == pytest.approx(
            _c1_corrected(raw, purity or 0.99)
        )
        changelog = next(out.parent.glob("changelog_*.md")).read_text(encoding="utf-8")
        assert f"- **Tracer Purity:** {changelog_line}\n" in changelog
    assert corrected["99%"] != pytest.approx(corrected["98.5%"], rel=1e-4)


def test_unlabelled_changelog_does_not_claim_a_tracer_purity(empty_db, tmp_path):
    generate_changelog(
        str(tmp_path / "export.xlsx"),
        internal_standard=None,
        use_legacy_integration=False,
        analysis_mode=AnalysisMode.UNLABELLED,
        mass_tolerance=0.2,
        min_peak_area_ratio=0.0,
    )
    changelog = next(tmp_path.glob("changelog_*.md")).read_text(encoding="utf-8")
    assert "Tracer Purity" not in changelog


def test_preview_correction_uses_the_given_purity():
    measured = _c1_measured(TRUTH, 0.95)
    series = np.outer(measured, np.ones(len(TIME)))
    truth_series = np.outer(TRUTH, np.ones(len(TIME)))

    np.testing.assert_allclose(make_area_corrector(C1, 0.95)(measured), TRUTH)
    np.testing.assert_allclose(make_time_series_corrector(C1, 0.95)(series), truth_series)
    assert not np.allclose(make_time_series_corrector(C1)(series), truth_series, rtol=1e-4)

    shown = plot_display(TIME, series, C1, use_corrected=True, tracer_purity=0.95)
    np.testing.assert_allclose(shown.intensity, truth_series)
    areas_95 = integrated_display_areas(
        np.asarray(TIME), series, C1, use_corrected=True, tracer_purity=0.95
    )
    areas_99 = integrated_display_areas(np.asarray(TIME), series, C1, use_corrected=True)
    assert areas_95[1] / sum(areas_95) == pytest.approx(0.7)
    assert areas_99[1] / sum(areas_99) != pytest.approx(0.7, rel=1e-4)


def test_ratio_chart_uses_the_widget_purity(qapp, empty_db):
    _insert_target()
    widget = IsotopologueRatioWidget()
    widget.use_corrected = True
    widget.tracer_purity = 0.95
    eic = EIC("S1", "Target", np.asarray(TIME), np.asarray(TRACES, dtype=np.float64))
    widget.update_ratios(
        "Target", [eic], raw_areas_by_sample={"S1": list(_c1_measured(TRUTH, 0.95))}
    )
    assert widget._current_ratios[0] == pytest.approx([0.3, 0.7])
    widget.close()


def test_low_purity_that_ill_conditions_a_matrix_refuses_export(qapp, empty_db, tmp_path):
    """Only at some purities: the export gate has to ask at the exporter's own."""
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO compounds (compound_name, retention_time, loffset, roffset, "
            "mass0, label_atoms, formula) VALUES ('Big', 1.0, 0.6, 0.6, 100.0, 30, 'C30H60')"
        )
    _insert_eic("S1", "Big", TIME, np.ones((31, len(TIME))))
    big = Compound(
        compound_name="Big", retention_time=1.0, loffset=0.6, roffset=0.6,
        label_atoms=30, mass0=100.0, formula="C30H60", label_type="C",
    )
    assert uncorrectable_reason(big) is None
    assert "ill-conditioned" in uncorrectable_reason(big, 0.5)
    ensure_corrections_for_export()
    with pytest.raises(RuntimeError, match="Big"):
        ensure_corrections_for_export(0.5)

    exporter = DataExporter(AnalysisMode.LABELLED)
    exporter.set_tracer_purity(0.5)
    failures = []
    worker = ExportWorker(exporter, str(tmp_path / "refused.xlsx"))
    worker.failed.connect(failures.append)
    worker.run()
    assert len(failures) == 1 and "Big" in failures[0]


def test_process_external_data_uses_the_given_purity(tmp_path):
    compounds_csv = tmp_path / "compounds.csv"
    compounds_csv.write_text(
        "name,tR,Mass0,lOffset,rOffset,LabelAtoms,Formula\nTarget,1.0,100.0,0.1,0.1,1,C1\n"
    )
    raw_in = tmp_path / "raw_in.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Raw Values"
    measured = _c1_measured(TRUTH, 0.95)
    for row in (
        ["Compound Name", None, "Target", "Target"],
        ["Mass", None, 100.0, 100.0],
        ["Isotope", None, 0, 1],
        ["tR (median)", None, 1.0, 1.0],
        ["tR (min to max)", None, "1 - 1", "1 - 1"],
        [None, "S1", float(measured[0]), float(measured[1])],
    ):
        sheet.append(row)
    workbook.save(raw_in)

    def corrected(**kwargs):
        out = tmp_path / f"rebuilt_{len(kwargs)}.xlsx"
        assert rebuild_export_from_files(str(compounds_csv), str(raw_in), str(out), **kwargs)
        sheet = openpyxl.load_workbook(out, data_only=True)["Corrected Values"]
        return [sheet.cell(6, 3).value, sheet.cell(6, 4).value]

    assert corrected(tracer_purity=0.95) == pytest.approx(list(TRUTH))
    assert corrected() == pytest.approx(_c1_corrected(measured, 0.99))


def test_session_round_trip_keeps_tracer_purity(tmp_path):
    assert session_export.export_session_method(
        str(tmp_path / "method"), tracer_purity=0.985
    )
    export_dir = tmp_path / "manic_session_export"
    path = export_dir / "method.json"
    assert json.loads(path.read_text(encoding="utf-8"))["tracer_purity"] == 0.985
    changelog = next(export_dir.glob("changelog_*.md")).read_text(encoding="utf-8")
    assert "**Tracer Purity:** 98.5%\n" in changelog
    assert session_export.read_session_processing_settings(str(path)).tracer_purity == 0.985


def test_unlabelled_session_records_no_tracer_purity(tmp_path):
    assert session_export.export_session_method(
        str(tmp_path / "method"), AnalysisMode.UNLABELLED, tracer_purity=0.985
    )
    export_dir = tmp_path / "manic_session_export"
    data = json.loads((export_dir / "method.json").read_text(encoding="utf-8"))
    assert data["tracer_purity"] is None
    changelog = next(export_dir.glob("changelog_*.md")).read_text(encoding="utf-8")
    assert "Tracer Purity" not in changelog


@pytest.mark.parametrize("stored", ["0.95", 0.49, 1.5, 95, True, None, float("nan")])
def test_unusable_session_purity_is_ignored(tmp_path, stored):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"tracer_purity": stored}))
    assert session_export.read_session_processing_settings(str(path)).tracer_purity is None


def test_import_applies_session_purity_and_older_sessions_keep_the_current(
    qapp, monkeypatch, tmp_path
):
    window = _make_window(monkeypatch)
    assert window.tracer_purity == DEFAULT_TRACER_PURITY
    window._validation_provider = DataProvider()

    session = tmp_path / "method.json"
    session.write_text(json.dumps({"tracer_purity": 0.95}))
    _import(monkeypatch, window, session)
    assert window.tracer_purity == 0.95
    assert window._validation_provider.tracer_purity == 0.95
    assert window.graph_view.tracer_purity == 0.95
    assert window.summary.isotopologue_ratios.tracer_purity == 0.95

    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"compounds": [], "session_overrides": []}))
    _import(monkeypatch, window, legacy)
    assert window.tracer_purity == 0.95
    window.close()
