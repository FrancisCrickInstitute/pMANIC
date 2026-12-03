from unittest.mock import Mock

import pytest

from manic.io.compounds_export import (
    export_compound_list,
    format_compound_list_export_message,
)
from manic.io.compounds_import import detect_compound_list_format, import_compound_excel
from manic.models import database
from manic.models.analysis import AnalysisMode


def _fresh_db(tmp_path, monkeypatch, name: str):
    db_path = tmp_path / name
    monkeypatch.setattr(database, "DB_FILE", db_path)
    database.init_db()
    return db_path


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
                (
                    "Pyruvate", 7.0, 0.08, 0.04, 174.0, 3,
                    "C6H12NO3Si", "C", 1, 2, 1,
                    20.0, None, "*_MM_01*,*_MM_02*", 0,
                ),
                (
                    "DeletedCmp", 8.0, 0.05, 0.05, 190.0, 1,
                    "C7H18O2Si2", "C", 0, 0, 0,
                    5.0, None, "*_MM_*", 1,
                ),
                (
                    "IS_Std", 15.5, 0.10, 0.10, 318.0, 0,
                    None, "C", 0, 0, 0,
                    1.0, 5.0, "*_MM_*", 0,
                ),
            ],
        )
        for sample, deleted in (("S1", 0), ("S2", 0), ("S3", 0), ("S4", 0), ("S_del", 1)):
            conn.execute(
                "INSERT INTO samples (sample_name, file_name, deleted) VALUES (?, ?, ?)",
                (sample, f"/fake/{sample}.cdf", deleted),
            )
        # Pyruvate active samples:
        #   tR: 7.0 (S3, S4 default), 7.2 (S1), 7.6 (S2) -> median 7.1, min 7.0, max 7.6
        #   lOffset: 0.08 (S3, S4), 0.12 (S1), 0.16 (S2) -> median 0.10, min 0.08, max 0.16
        #   rOffset: 0.04 (all active) -> median 0.04 (no difference)
        # IS_Std: all 4 active samples shifted uniformly to 15.75 / 0.12 / 0.14.
        # S_del has extreme values (sample_deleted=0) and must be excluded.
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

    out = tmp_path / "labelled_compounds.xlsx"
    result = export_compound_list(out, AnalysisMode.LABELLED)

    assert result.compound_count == 2
    assert [name for name, _ in result.differing_compounds] == ["Pyruvate"]
    assert detect_compound_list_format(out) is AnalysisMode.LABELLED

    title_text, info_text = format_compound_list_export_message(result)
    assert "2 compounds" in title_text
    assert "Pyruvate" in info_text
    assert "tR 7 to 7.6" in info_text
    assert "lOffset 0.08 to 0.16" in info_text
    assert "rOffset" not in info_text
    assert "IS_Std" not in info_text
    assert "median" in info_text
    assert "Export Session" in info_text

    _fresh_db(tmp_path, monkeypatch, "reimported_labelled.db")
    imported_count = import_compound_excel(out, AnalysisMode.LABELLED)
    assert imported_count == 2

    with database.get_connection() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT compound_name, retention_time, mass0, loffset, roffset,
                       label_atoms, formula, label_type, tbdms, meox, me,
                       amount_in_std_mix, int_std_amount, mm_files
                FROM compounds
                WHERE deleted = 0
                ORDER BY id
                """
            ).fetchall()
        ]

    assert [r["compound_name"] for r in rows] == ["Pyruvate", "IS_Std"]
    assert rows[0] == {
        "compound_name": "Pyruvate",
        "retention_time": pytest.approx(7.1),
        "mass0": pytest.approx(174.0),
        "loffset": pytest.approx(0.10),
        "roffset": pytest.approx(0.04),
        "label_atoms": 3,
        "formula": "C6H12NO3Si",
        "label_type": "C",
        "tbdms": 1,
        "meox": 2,
        "me": 1,
        "amount_in_std_mix": pytest.approx(20.0),
        "int_std_amount": None,
        "mm_files": "*_MM_01*,*_MM_02*",
    }
    assert rows[1] == {
        "compound_name": "IS_Std",
        "retention_time": pytest.approx(15.75),
        "mass0": pytest.approx(318.0),
        "loffset": pytest.approx(0.12),
        "roffset": pytest.approx(0.14),
        "label_atoms": 0,
        "formula": None,
        "label_type": "C",
        "tbdms": 0,
        "meox": 0,
        "me": 0,
        "amount_in_std_mix": pytest.approx(1.0),
        "int_std_amount": pytest.approx(5.0),
        "mm_files": "*_MM_*",
    }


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
        # Citrate active samples:
        #   tR: 12.0 (S1 default), 12.1 (S2), 12.4 (S3) -> median 12.1
        #   lOffset: 0.10 (S1), 0.14 (S2), 0.16 (S3) -> median 0.14
        #   rOffset: 0.12 (S1), 0.12 (S2), 0.18 (S3) -> median 0.12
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

    out = tmp_path / "unlabelled_compounds.xlsx"
    result = export_compound_list(out, AnalysisMode.UNLABELLED)

    assert result.compound_count == 2
    assert [name for name, _ in result.differing_compounds] == ["Citrate"]
    assert detect_compound_list_format(out) is AnalysisMode.UNLABELLED

    _fresh_db(tmp_path, monkeypatch, "reimported_unlabelled.db")
    imported_count = import_compound_excel(out, AnalysisMode.UNLABELLED)
    assert imported_count == 2

    with database.get_connection() as conn:
        compounds = [
            dict(r)
            for r in conn.execute(
                """
                SELECT compound_name, retention_time, loffset, roffset, mass0,
                       rt_tolerance, amount_in_std_mix, int_std_amount, mm_files
                FROM compounds
                WHERE deleted = 0
                ORDER BY id
                """
            ).fetchall()
        ]
        ions = [
            dict(r)
            for r in conn.execute(
                """
                SELECT compound_name, role, ordinal, mz, expected_ratio, ratio_tolerance
                FROM compound_ions
                ORDER BY compound_name,
                         CASE role WHEN 'quantifier' THEN 0 ELSE 1 END,
                         ordinal
                """
            ).fetchall()
        ]

    assert compounds == [
        {
            "compound_name": "Citrate",
            "retention_time": pytest.approx(12.1),
            "loffset": pytest.approx(0.14),
            "roffset": pytest.approx(0.12),
            "mass0": pytest.approx(273.0),
            "rt_tolerance": pytest.approx(0.25),
            "amount_in_std_mix": pytest.approx(2.5),
            "int_std_amount": None,
            "mm_files": "*MM*",
        },
        {
            "compound_name": "SingleQual",
            "retention_time": pytest.approx(6.5),
            "loffset": pytest.approx(0.08),
            "roffset": pytest.approx(0.08),
            "mass0": pytest.approx(116.0),
            "rt_tolerance": pytest.approx(0.18),
            "amount_in_std_mix": pytest.approx(1.0),
            "int_std_amount": pytest.approx(10.0),
            "mm_files": None,
        },
    ]
    assert ions == [
        {
            "compound_name": "Citrate",
            "role": "quantifier",
            "ordinal": 0,
            "mz": pytest.approx(273.0),
            "expected_ratio": None,
            "ratio_tolerance": None,
        },
        {
            "compound_name": "Citrate",
            "role": "qualifier",
            "ordinal": 1,
            "mz": pytest.approx(147.0),
            "expected_ratio": pytest.approx(0.42),
            "ratio_tolerance": pytest.approx(0.25),
        },
        {
            "compound_name": "Citrate",
            "role": "qualifier",
            "ordinal": 2,
            "mz": pytest.approx(73.0),
            "expected_ratio": pytest.approx(0.15),
            "ratio_tolerance": pytest.approx(0.0),
        },
        {
            "compound_name": "SingleQual",
            "role": "quantifier",
            "ordinal": 0,
            "mz": pytest.approx(116.0),
            "expected_ratio": None,
            "ratio_tolerance": None,
        },
        {
            "compound_name": "SingleQual",
            "role": "qualifier",
            "ordinal": 1,
            "mz": pytest.approx(147.0),
            "expected_ratio": None,
            "ratio_tolerance": None,
        },
    ]


def test_export_message_omits_differing_section_when_all_samples_match(
    empty_db, tmp_path
):
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO compounds (compound_name, retention_time, loffset, roffset, "
            "mass0, label_atoms, formula) VALUES ('Alanine', 7.74, 0.07, 0.03, 116.0, 2, 'C5H14NSi')"
        )
    out = tmp_path / "uniform.xlsx"
    result = export_compound_list(out, AnalysisMode.LABELLED)
    assert result.differing_compounds == ()

    text, info = format_compound_list_export_message(result)
    assert "1 compound " in text
    assert "median" not in info
    assert "Alanine" not in info
    assert "Export Session" in info


def test_main_window_export_compound_list_action_and_dialog(
    qapp, empty_db, tmp_path, monkeypatch
):
    from PySide6.QtWidgets import QFileDialog
    from conftest import _make_window

    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO compounds (compound_name, retention_time, loffset, roffset, "
            "mass0, label_atoms, formula) VALUES ('Pyruvate', 7.09, 0.08, 0.035, 174.0, 3, 'C6H12NO3Si')"
        )

    window = _make_window(monkeypatch)
    shown = []
    out = tmp_path / "exported_list.xlsx"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(out), ""))
    monkeypatch.setattr(
        window,
        "_create_message_box",
        lambda kind, title, text, info="", *a: shown.append((kind, title, text, info)) or Mock(),
    )
    try:
        window.compound_data_loaded = False
        window._update_menu_states()
        assert not window.export_compound_list_action.isEnabled()
        assert window.export_compound_list_action.isEnabled() == window.export_method_action.isEnabled()

        window.compound_data_loaded = True
        window._update_menu_states()
        assert window.export_compound_list_action.isEnabled()

        window.export_compound_list()
    finally:
        window.close()

    assert out.exists()
    assert len(shown) == 1
    kind, title, text, info = shown[0]
    assert kind == "information"
    assert title == "Compound List Exported"
    assert "1 compound" in text
    assert "Export Session" in info
