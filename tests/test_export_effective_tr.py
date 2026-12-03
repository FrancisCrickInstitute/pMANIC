from io import BytesIO
import zlib

import numpy as np
import openpyxl
import pytest
import xlsxwriter

from manic.io.data_exporter import DataExporter
from manic.io.data_provider import DataProvider
from manic.io.legacy_rebuild import rebuild_export_from_files
from manic.models import database
from manic.models.analysis import AnalysisMode
from manic.models.session_activity import FieldSummary, effective_window_summaries
from manic.sheet_generators import raw_values


def _insert_eic(sample: str, compound: str, time, matrix, *, deleted: int = 0) -> None:
    with database.get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO samples (sample_name, file_name, deleted) VALUES (?, ?, ?)",
            (sample, f"/fake/{sample}.cdf", deleted),
        )
        conn.execute(
            "INSERT INTO eic (sample_name, compound_name, x_axis, y_axis, rt_window) "
            "VALUES (?, ?, ?, ?, 0.6)",
            (
                sample,
                compound,
                zlib.compress(np.asarray(time, dtype=np.float64).tobytes()),
                zlib.compress(np.asarray(matrix, dtype=np.float64).ravel().tobytes()),
            ),
        )


def test_effective_window_summaries_with_zero_active_samples(empty_db):
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO compounds (compound_name, retention_time, loffset, roffset, "
            "mass0, label_atoms, formula) VALUES ('Pyruvate', 7.25, 0.15, 0.25, 174.0, 1, 'C3H4O3')"
        )
        conn.execute(
            "INSERT INTO samples (sample_name, file_name, deleted) VALUES ('DeletedSample', '/fake/d.cdf', 1)"
        )
        conn.execute(
            "INSERT INTO session_activity (compound_name, sample_name, retention_time, loffset, roffset, sample_deleted) "
            "VALUES ('Pyruvate', 'DeletedSample', 99.0, 9.0, 9.0, 0)"
        )

    summaries = effective_window_summaries()
    assert summaries["Pyruvate"].retention_time == FieldSummary(7.25, 7.25, 7.25)
    assert summaries["Pyruvate"].loffset == FieldSummary(0.15, 0.15, 0.15)
    assert summaries["Pyruvate"].roffset == FieldSummary(0.25, 0.25, 0.25)


def test_labelled_export_writes_effective_tr_median_and_range_excluding_deleted_samples(
    empty_db, tmp_path
):
    with database.get_connection() as conn:
        # Shifted: active samples 10.0, 10.0, 10.4, 10.8 -> even median 10.2, range '10 - 10.8'.
        # Uniform: every active sample moved to 5.75 -> both rows hold numeric 5.75.
        # S_del carries absurd overrides with sample_deleted=0 and must be excluded.
        conn.execute(
            "INSERT INTO compounds (compound_name, retention_time, loffset, roffset, "
            "mass0, label_atoms, formula) VALUES "
            "('Shifted', 10.0, 0.2, 0.2, 100.0, 1, 'C1'), "
            "('Uniform', 5.5, 0.2, 0.2, 200.0, 0, NULL)"
        )
        for sample, deleted in (("S1", 0), ("S2", 0), ("S3", 0), ("S4", 0), ("S_del", 1)):
            conn.execute(
                "INSERT INTO samples (sample_name, file_name, deleted) VALUES (?, ?, ?)",
                (sample, f"/fake/{sample}.cdf", deleted),
            )
        conn.executemany(
            "INSERT INTO session_activity "
            "(compound_name, sample_name, retention_time, loffset, roffset, sample_deleted) "
            "VALUES (?, ?, ?, ?, ?, 0)",
            [
                ("Shifted", "S1", 10.4, 0.2, 0.2),
                ("Shifted", "S2", 10.8, 0.2, 0.2),
                ("Shifted", "S_del", 99.0, 0.2, 0.2),
                ("Uniform", "S1", 5.75, 0.2, 0.2),
                ("Uniform", "S2", 5.75, 0.2, 0.2),
                ("Uniform", "S3", 5.75, 0.2, 0.2),
                ("Uniform", "S4", 5.75, 0.2, 0.2),
                ("Uniform", "S_del", 88.0, 0.2, 0.2),
            ],
        )

    for sample in ("S1", "S2", "S3", "S4"):
        _insert_eic(sample, "Shifted", [9.5, 10.0, 10.4, 10.8, 11.2], [[0, 5, 10, 5, 0], [0, 1, 2, 1, 0]])
        _insert_eic(sample, "Uniform", [5.2, 5.5, 5.75, 6.0, 6.3], [[0, 4, 8, 4, 0]])

    out = tmp_path / "labelled_tr.xlsx"
    assert DataExporter(AnalysisMode.LABELLED).export_to_excel(str(out), include_carbon_enrichment=True)

    wb = openpyxl.load_workbook(out, data_only=True)
    assert wb["Raw Values"]["A4"].value == "tR (median)"
    assert wb["Raw Values"]["A5"].value == "tR (min to max)"

    # Per-isotopologue sheets: C-D = Shifted (M0, M1), E = Uniform (M0).
    for sheet_name in ("Raw Values", "Corrected Values", "Isotope Ratio"):
        ws = wb[sheet_name]
        assert [ws["C4"].value, ws["D4"].value, ws["E4"].value] == [
            pytest.approx(10.2), pytest.approx(10.2), pytest.approx(5.75)
        ]
        assert [ws["C5"].value, ws["D5"].value, ws["E5"].value] == [
            "10 - 10.8", "10 - 10.8", pytest.approx(5.75)
        ]
        assert [ws.cell(row, 2).value for row in range(6, 10)] == ["S1", "S2", "S3", "S4"]

    # Per-compound sheets: C = Shifted, D = Uniform.
    for sheet_name in ("% Label Incorporation", "% Carbons Labelled", "Abundances"):
        ws = wb[sheet_name]
        assert [ws["C4"].value, ws["D4"].value] == [pytest.approx(10.2), pytest.approx(5.75)]
        assert [ws["C5"].value, ws["D5"].value] == ["10 - 10.8", pytest.approx(5.75)]
    assert wb["Abundances"]["A6"].value == "Units"
    assert [wb["Abundances"].cell(row, 2).value for row in range(7, 11)] == ["S1", "S2", "S3", "S4"]


def test_unlabelled_export_writes_effective_tr_median_and_range_excluding_deleted_samples(
    empty_db, tmp_path
):
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO compounds (compound_name, retention_time, loffset, roffset, "
            "mass0, label_atoms, rt_tolerance) VALUES "
            "('Target', 3.0, 0.2, 0.2, 217.0, 0, 0.2), "
            "('Steady', 6.125, 0.2, 0.2, 147.0, 0, 0.2)"
        )
        conn.executemany(
            "INSERT INTO compound_ions (compound_name, role, ordinal, mz, expected_ratio, ratio_tolerance) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("Target", "quantifier", 0, 217.0, None, None),
                ("Target", "qualifier", 1, 147.0, 0.5, 0.2),
                ("Steady", "quantifier", 0, 147.0, None, None),
                ("Steady", "qualifier", 1, 73.0, 0.5, 0.2),
            ],
        )
        for sample, deleted in (("S1", 0), ("S2", 0), ("S3", 0), ("S_del", 1)):
            conn.execute(
                "INSERT INTO samples (sample_name, file_name, deleted) VALUES (?, ?, ?)",
                (sample, f"/fake/{sample}.cdf", deleted),
            )
        # Target active samples: 3.0 (S1 default), 3.05 (S2), 3.25 (S3) -> odd median 3.05, range '3 - 3.25'.
        conn.executemany(
            "INSERT INTO session_activity "
            "(compound_name, sample_name, retention_time, loffset, roffset, sample_deleted) "
            "VALUES (?, ?, ?, ?, ?, 0)",
            [
                ("Target", "S2", 3.05, 0.2, 0.2),
                ("Target", "S3", 3.25, 0.2, 0.2),
                ("Target", "S_del", 50.0, 0.2, 0.2),
            ],
        )

    for sample in ("S1", "S2", "S3"):
        _insert_eic(sample, "Target", [2.5, 3.0, 3.5], [[0, 10, 0], [0, 5, 0]])
        _insert_eic(sample, "Steady", [5.5, 6.125, 6.5], [[0, 8, 0], [0, 4, 0]])

    out = tmp_path / "unlabelled_tr.xlsx"
    assert DataExporter(AnalysisMode.UNLABELLED).export_to_excel(str(out))

    wb = openpyxl.load_workbook(out, data_only=True)
    for sheet_name, first_sample_row in (("Raw Values", 5), ("Abundances", 6)):
        ws = wb[sheet_name]
        assert [ws["C3"].value, ws["D3"].value] == [pytest.approx(3.05), pytest.approx(6.125)]
        assert [ws["C4"].value, ws["D4"].value] == ["3 - 3.25", pytest.approx(6.125)]
        assert [ws.cell(row, 2).value for row in range(first_sample_row, first_sample_row + 3)] == [
            "S1", "S2", "S3"
        ]


def test_legacy_rebuild_uses_compound_list_tr_explicitly(tmp_path):
    compounds_csv = tmp_path / "compounds.csv"
    compounds_csv.write_text(
        "name,tR,Mass0,lOffset,rOffset,LabelAtoms,Formula\n"
        "Ala,4.25,116.0,0.1,0.1,1,C3H7NO2\n"
    )
    raw_in = tmp_path / "raw_in.xlsx"
    wb_in = openpyxl.Workbook()
    ws_in = wb_in.active
    ws_in.title = "Raw Values"
    for row in (
        ["Compound Name", None, "Ala", "Ala"],
        ["Mass", None, 116.0, 116.0],
        ["Isotope", None, 0, 1],
        ["tR (median)", None, 4.3, 4.3],
        ["tR (min to max)", None, "4.2 - 4.4", "4.2 - 4.4"],
        [None, "S1", 100.0, 10.0],
    ):
        ws_in.append(row)
    wb_in.save(raw_in)

    out = tmp_path / "rebuilt.xlsx"
    assert rebuild_export_from_files(str(compounds_csv), str(raw_in), str(out))

    wb_out = openpyxl.load_workbook(out, data_only=True)
    for sheet_name, sample_row in (
        ("Raw Values", 6),
        ("Corrected Values", 6),
        ("Isotope Ratio", 6),
        ("% Label Incorporation", 6),
        ("Abundances", 7),
    ):
        ws = wb_out[sheet_name]
        assert [ws["C4"].value, ws["C5"].value] == [pytest.approx(4.25), pytest.approx(4.25)]
        assert ws.cell(sample_row, 2).value == "S1"


def test_database_provider_without_summaries_uses_session_overrides(empty_db):
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO compounds (compound_name, retention_time, loffset, roffset, "
            "mass0, label_atoms) VALUES ('Ala', 5.0, 0.2, 0.2, 116.0, 0)"
        )
    for sample in ("S1", "S2"):
        _insert_eic(sample, "Ala", [4.5, 5.0, 5.5], [[0, 10, 0]])
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO session_activity (compound_name, sample_name, retention_time, loffset, roffset, sample_deleted) "
            "VALUES ('Ala', 'S2', 5.4, 0.2, 0.2, 0)"
        )

    buf = BytesIO()
    with xlsxwriter.Workbook(buf, {"in_memory": True}) as wb:
        raw_values.write(wb, DataExporter(), None, 0, 100, provider=DataProvider())
    buf.seek(0)
    ws = openpyxl.load_workbook(buf, data_only=True)["Raw Values"]
    assert ws["C4"].value == pytest.approx(5.2)
    assert ws["C5"].value == "5 - 5.4"
