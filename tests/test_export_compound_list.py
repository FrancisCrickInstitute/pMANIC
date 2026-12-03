from unittest.mock import Mock

import pytest

from manic.io import compounds_export
from manic.io.compounds_export import export_compound_list
from manic.io.compounds_import import detect_compound_list_format, import_compound_excel
from manic.models import database
from manic.models.analysis import AnalysisMode
from manic.models.session_activity import CompoundWindowSummary, FieldSummary


def _fresh_db(tmp_path, monkeypatch, name: str):
    db_path = tmp_path / name
    monkeypatch.setattr(database, "DB_FILE", db_path)
    database.init_db()
    return db_path


def _read_rows(query: str) -> list[dict]:
    with database.get_connection() as conn:
        return [dict(r) for r in conn.execute(query).fetchall()]


def _approx_rows(rows: list[dict]) -> list[dict]:
    return [
        {k: pytest.approx(v) if isinstance(v, float) else v for k, v in row.items()}
        for row in rows
    ]


def test_labelled_compound_list_export_and_reimport_roundtrip(
    empty_db, tmp_path, monkeypatch
):
    with database.get_connection() as conn:
        conn.executemany(
            """
            INSERT INTO compounds (
                compound_name, retention_time, loffset, roffset, mass0, label_atoms,
                formula, label_type, tbdms, meox, me,
                amount_in_std_mix, int_std_amount, mm_files, deleted
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("Pyruvate", 7.0, 0.08, 0.04, 174.0, 3, "C6H12NO3Si", "C", 1, 2, 1, 20.0, None, "*_MM_01*,*_MM_02*", 0),
                ("DeletedCmp", 8.0, 0.05, 0.05, 190.0, 1, "C7H18O2Si2", "C", 0, 0, 0, 5.0, None, "*_MM_*", 1),
                ("IS_Std", 15.5, 0.10, 0.10, 318.0, 0, None, "C", 0, 0, 0, 1.0, 5.0, "*_MM_*", 0),
            ],
        )
        for sample, deleted in (("S1", 0), ("S2", 0), ("S3", 0), ("S4", 0), ("S_del", 1)):
            conn.execute(
                "INSERT INTO samples (sample_name, file_name, deleted) VALUES (?, ?, ?)",
                (sample, f"/fake/{sample}.cdf", deleted),
            )
        # Pyruvate active samples: tR 7.0/7.0/7.2/7.6 -> median 7.1; lOffset 0.08/0.08/0.12/0.16 -> 0.10; rOffset 0.04.
        # IS_Std: all 4 active samples moved alike to 15.75 / 0.12 / 0.14. S_del must be excluded.
        conn.executemany(
            """
            INSERT INTO session_activity
                (compound_name, sample_name, retention_time, loffset, roffset, sample_deleted)
            VALUES (?, ?, ?, ?, ?, 0)
            """,
            [
                ("Pyruvate", "S1", 7.2, 0.12, 0.04),
                ("Pyruvate", "S2", 7.6, 0.16, 0.04),
                ("Pyruvate", "S_del", 99.0, 9.0, 9.0),
                ("IS_Std", "S1", 15.75, 0.12, 0.14),
                ("IS_Std", "S2", 15.75, 0.12, 0.14),
                ("IS_Std", "S3", 15.75, 0.12, 0.14),
                ("IS_Std", "S4", 15.75, 0.12, 0.14),
                ("IS_Std", "S_del", 88.0, 8.0, 8.0),
            ],
        )

    query = """
        SELECT compound_name, retention_time, mass0, loffset, roffset,
               label_atoms, formula, label_type, tbdms, meox, me,
               amount_in_std_mix, int_std_amount, mm_files
        FROM compounds WHERE deleted = 0 ORDER BY id
    """
    expected = _read_rows(query)
    expected[0].update(retention_time=7.1, loffset=0.10, roffset=0.04)
    expected[1].update(retention_time=15.75, loffset=0.12, roffset=0.14)

    out = tmp_path / "labelled_compounds.xlsx"
    result = export_compound_list(out, AnalysisMode.LABELLED)

    assert result.compound_count == 2
    assert result.differing_compounds == (
        (
            "Pyruvate",
            CompoundWindowSummary(
                FieldSummary(7.1, 7.0, 7.6),
                FieldSummary(0.10, 0.08, 0.16),
                FieldSummary(0.04, 0.04, 0.04),
            ),
        ),
    )
    assert detect_compound_list_format(out) is AnalysisMode.LABELLED

    _fresh_db(tmp_path, monkeypatch, "reimported_labelled.db")
    assert import_compound_excel(out, AnalysisMode.LABELLED) == 2
    assert _read_rows(query) == _approx_rows(expected)


def test_unlabelled_compound_list_export_and_reimport_roundtrip(
    empty_db, tmp_path, monkeypatch
):
    with database.get_connection() as conn:
        conn.executemany(
            """
            INSERT INTO compounds (
                compound_name, retention_time, loffset, roffset, mass0, label_atoms,
                rt_tolerance, amount_in_std_mix, int_std_amount, mm_files, deleted
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
            """,
            [
                ("Citrate", 12.0, 0.10, 0.12, 273.0, 0.25, 2.5, None, "*MM*", 0),
                ("DeletedTarget", 13.0, 0.10, 0.10, 200.0, 0.20, 1.0, None, None, 1),
                ("SingleQual", 6.5, 0.08, 0.08, 116.0, 0.18, 1.0, 10.0, None, 0),
            ],
        )
        conn.executemany(
            """
            INSERT INTO compound_ions
                (compound_name, role, ordinal, mz, expected_ratio, ratio_tolerance)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                ("Citrate", "quantifier", 0, 273.0, None, None),
                ("Citrate", "qualifier", 1, 147.0, 0.42, 0.25),
                ("Citrate", "qualifier", 2, 73.0, 0.15, 0.0),
                ("DeletedTarget", "quantifier", 0, 200.0, None, None),
                ("DeletedTarget", "qualifier", 1, 150.0, 0.5, 0.2),
                ("SingleQual", "quantifier", 0, 116.0, None, None),
                ("SingleQual", "qualifier", 1, 147.0, None, None),
            ],
        )
        for sample, deleted in (("S1", 0), ("S2", 0), ("S3", 0), ("S_del", 1)):
            conn.execute(
                "INSERT INTO samples (sample_name, file_name, deleted) VALUES (?, ?, ?)",
                (sample, f"/fake/{sample}.cdf", deleted),
            )
        # Citrate active samples: tR 12.0/12.1/12.4 -> 12.1; lOffset 0.10/0.14/0.16 -> 0.14; rOffset 0.12/0.12/0.18 -> 0.12.
        conn.executemany(
            """
            INSERT INTO session_activity
                (compound_name, sample_name, retention_time, loffset, roffset, sample_deleted)
            VALUES (?, ?, ?, ?, ?, 0)
            """,
            [
                ("Citrate", "S2", 12.1, 0.14, 0.12),
                ("Citrate", "S3", 12.4, 0.16, 0.18),
                ("Citrate", "S_del", 40.0, 4.0, 4.0),
            ],
        )

    comp_query = """
        SELECT compound_name, retention_time, loffset, roffset, mass0,
               rt_tolerance, amount_in_std_mix, int_std_amount, mm_files
        FROM compounds WHERE deleted = 0 ORDER BY id
    """
    ion_order = "ORDER BY ci.compound_name, CASE ci.role WHEN 'quantifier' THEN 0 ELSE 1 END, ci.ordinal"
    expected_compounds = _read_rows(comp_query)
    expected_compounds[0].update(retention_time=12.1, loffset=0.14, roffset=0.12)
    expected_ions = _read_rows(
        f"SELECT ci.compound_name, ci.role, ci.ordinal, ci.mz, ci.expected_ratio, ci.ratio_tolerance "
        f"FROM compound_ions ci JOIN compounds c ON c.compound_name = ci.compound_name AND c.deleted = 0 {ion_order}"
    )

    out = tmp_path / "unlabelled_compounds.xlsx"
    result = export_compound_list(out, AnalysisMode.UNLABELLED)

    assert result.compound_count == 2
    assert [name for name, _ in result.differing_compounds] == ["Citrate"]
    assert detect_compound_list_format(out) is AnalysisMode.UNLABELLED

    _fresh_db(tmp_path, monkeypatch, "reimported_unlabelled.db")
    assert import_compound_excel(out, AnalysisMode.UNLABELLED) == 2
    assert _read_rows(comp_query) == _approx_rows(expected_compounds)
    assert _read_rows(
        f"SELECT ci.compound_name, ci.role, ci.ordinal, ci.mz, ci.expected_ratio, ci.ratio_tolerance "
        f"FROM compound_ions ci {ion_order}"
    ) == _approx_rows(expected_ions)


def test_failed_compound_list_export_leaves_no_file(empty_db, tmp_path, monkeypatch):
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO compounds (compound_name, retention_time, loffset, roffset, "
            "mass0, label_atoms, formula) VALUES ('Pyruvate', 7.0, 0.1, 0.1, 174.0, 3, 'C3H4O3')"
        )

    def fail_write(*args):
        raise RuntimeError("write failed")

    monkeypatch.setattr(compounds_export, "_write_cell", fail_write)
    out = tmp_path / "truncated.xlsx"
    with pytest.raises(RuntimeError, match="write failed"):
        export_compound_list(out, AnalysisMode.LABELLED)
    assert not out.exists()


def test_main_window_exports_compound_list(qapp, empty_db, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog
    from conftest import _make_window

    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO compounds (compound_name, retention_time, loffset, roffset, "
            "mass0, label_atoms, formula) VALUES ('Pyruvate', 7.09, 0.08, 0.035, 174.0, 3, 'C6H12NO3Si')"
        )

    window = _make_window(monkeypatch)
    stem = tmp_path / "exported_list"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(stem), ""))
    shown = []
    monkeypatch.setattr(
        window, "_create_message_box", lambda kind, *a: shown.append(kind) or Mock()
    )
    try:
        window.export_compound_list()
    finally:
        window.close()

    assert shown == ["information"]
    assert detect_compound_list_format(stem.with_suffix(".xlsx")) is AnalysisMode.LABELLED
