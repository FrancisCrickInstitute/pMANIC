from __future__ import annotations

import numpy as np
import openpyxl
import pytest
from PySide6.QtTest import QTest

from manic.io.compound_reader import read_compound
from manic.io.compounds_import import detect_compound_list_format, import_compound_excel
from manic.io.data_exporter import DataExporter
from manic.io.data_provider import DataProvider
from manic.io.demo_dataset import (
    DEMO_INTERNAL_STANDARD,
    DEMO_SAMPLES,
    demo_compound_rows,
    demo_directory,
    export_compound_list_template,
    generate_demo_dataset,
)
from manic.io.eic_importer import import_eics
from manic.models import database
from manic.models.analysis import AnalysisMode
from manic.processors.eic_processing import get_eics_for_compound


@pytest.mark.parametrize("mode", [AnalysisMode.LABELLED, AnalysisMode.UNLABELLED])
def test_demo_dataset_generates_imports_and_exports(tmp_path, mode):
    # Stale files from an older demo run must be cleared before regenerating.
    target_dir = demo_directory(mode)
    target_dir.mkdir(parents=True)
    stale_cdf = target_dir / "Stale_Old_Sample.cdf"
    stale_cdf.write_bytes(b"stale")

    demo = generate_demo_dataset(mode)
    assert demo.directory == target_dir
    assert not stale_cdf.exists()
    assert sorted(p.stem for p in demo.directory.glob("*.cdf")) == sorted(DEMO_SAMPLES)

    import_compound_excel(demo.compound_list, analysis_mode=mode)
    # Must extract cleanly at both extremes of Settings mass tolerance (0.01 to 1.00 Da).
    for tol in (0.01, 0.20, 1.00):
        rows = import_eics(demo.directory, mass_tol=tol)
        assert rows == len(DEMO_SAMPLES) * len(demo_compound_rows(mode))
        for row in demo_compound_rows(mode):
            name = row[0]
            expected_tr = float(row[1])
            comp = read_compound(name)
            eics = get_eics_for_compound(name, list(DEMO_SAMPLES))
            assert len(eics) == len(DEMO_SAMPLES)
            for eic in eics:
                n_channels = max(1, eic.intensity.size // eic.time.size)
                primary = eic.intensity.reshape(n_channels, -1)[0]
                apex_tr = float(eic.time[int(np.argmax(primary))])
                assert abs(apex_tr - expected_tr) < comp.loffset + 0.05

    # Re-extract at default tolerance before checking exported values.
    import_eics(demo.directory, mass_tol=0.20)
    # The docs promise a Below threshold badge on the low succinate peak, and only there.
    succinate = demo_compound_rows(mode)[3][0]
    verdicts = [
        DataProvider().peak_verdict(sample, succinate, DEMO_INTERNAL_STANDARD, 0.005)
        for sample in DEMO_SAMPLES
    ]
    assert verdicts == ["pass", "pass", "pass", "fail"]

    out_xlsx = tmp_path / f"demo_{mode.value}.xlsx"
    exporter = DataExporter(mode)
    exporter.set_internal_standard(DEMO_INTERNAL_STANDARD)
    assert exporter.export_to_excel(str(out_xlsx))

    wb = openpyxl.load_workbook(out_xlsx, data_only=True)
    abund = wb["Abundances"]
    units_row = next(r for r in abund.iter_rows(values_only=True) if r[0] == "Units")
    assert list(units_row[2:6]) == ["nmol", "nmol", "nmol", "nmol"]

    if mode is AnalysisMode.LABELLED:
        inc = wb["% Label Incorporation"]
        by_sample = {r[1]: r[2:6] for r in inc.iter_rows(values_only=True) if r[1] in DEMO_SAMPLES}
        assert by_sample["Demo_Control_01"][1] < 1.0
        assert by_sample["Demo_Treated_01"][1] > 50.0
    else:
        qc = wb["Qualifier QC"]
        by_sample = {r[1]: r for r in qc.iter_rows(values_only=True) if r[1] in DEMO_SAMPLES}
        assert by_sample["Demo_Control_01"][-1] == "Pass"
        assert by_sample["Demo_Treated_01"][-1] == "Partial"


@pytest.mark.parametrize("mode", [AnalysisMode.LABELLED, AnalysisMode.UNLABELLED])
def test_compound_list_template_round_trips(tmp_path, mode):
    out = tmp_path / f"template_{mode.value}.xlsx"
    export_compound_list_template(out, mode)
    assert detect_compound_list_format(out) is mode
    import_compound_excel(out, analysis_mode=mode)
    with database.get_connection() as conn:
        names = [
            r["compound_name"]
            for r in conn.execute("SELECT compound_name FROM compounds WHERE deleted = 0 ORDER BY id").fetchall()
        ]
    assert len(names) == len(demo_compound_rows(mode))
    assert names[0] == "Example scyllo-Inositol"
    assert all(name.startswith("Example ") and "(" not in name for name in names)


def test_load_demo_dataset_skips_recents_and_disables_action(qapp, monkeypatch):
    import time

    from conftest import _make_window
    from manic.ui import main_window as main_window_module

    monkeypatch.setattr(main_window_module, "start_pool", lambda: None)
    window = _make_window(monkeypatch, AnalysisMode.LABELLED)
    monkeypatch.setattr(window, "show_post_load_checklist", lambda: None)
    try:
        assert window.load_demo_action.isEnabled()
        window.load_demo_dataset()
        deadline = time.monotonic() + 10.0
        while not window.cdf_data_loaded and time.monotonic() < deadline:
            QTest.qWait(20)
        assert window.compound_data_loaded
        assert window.cdf_data_loaded
        assert not window.load_demo_action.isEnabled()
        assert window._recent_compounds.paths() == []
        assert window._recent_cdf.paths() == []
    finally:
        window.close()
