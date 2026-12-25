"""Importing a session re-extracts the EICs not centred on its tRs (issues 195 and 264)."""

import numpy as np
import pytest
from test_cdf_reader import _write_cdf

from manic.io import eic_importer
from manic.models import database

SAMPLES = ("Moved", "Nudged", "Kept", "Untouched", "Deleted")


def _rows():
    with database.get_connection() as conn:
        return {
            (row["compound_name"], row["sample_name"]): tuple(row)
            for row in conn.execute(
                "SELECT compound_name, sample_name, x_axis, y_axis, rt_window, "
                "extraction_rt, corrected, deleted FROM eic"
            )
        }


@pytest.fixture
def session(tmp_path, monkeypatch):
    """Two compounds in five samples. Returns the paths opened from here on."""
    for index, sample in enumerate(SAMPLES):
        _write_cdf(tmp_path / f"{sample}.cdf", np.arange(6.0, 8.0, 0.05) + index / 1000)
    with database.get_connection() as conn:
        conn.executemany(
            "INSERT INTO compounds (compound_name, retention_time, loffset, roffset, "
            "mass0, label_atoms) VALUES (?, ?, 0.1, 0.1, ?, 1)",
            [("Early", 6.5, 174.0), ("Late", 7.3, 175.0)],
        )
    eic_importer.import_eics(tmp_path)
    with database.get_connection() as conn:
        # One sample moved, one nudged inside its EIC, one kept its tR, one
        # unedited, one deleted.
        for sample, shift, deleted in (
            ("Moved", 0.3, 0),
            ("Nudged", 0.05, 0),
            ("Kept", 0.0, 0),
            ("Deleted", 0.3, 1),
        ):
            conn.execute(
                "INSERT INTO session_activity (compound_name, sample_name, retention_time, "
                "loffset, roffset, sample_deleted) "
                "SELECT compound_name, ?, retention_time + ?, 0.1, 0.1, ? FROM compounds",
                (sample, shift, deleted),
            )
    opened = []
    read = eic_importer.read_cdf_file

    def counted(path, *args):
        opened.append(path.stem)
        return read(path, *args)

    monkeypatch.setattr(eic_importer, "read_cdf_file", counted)
    return opened


def test_import_reextracts_only_moved_samples_opening_each_file_once(session):
    before = _rows()
    assert eic_importer.reextract_session_eics(0.2) == []
    after = _rows()

    assert sorted(session) == ["Moved", "Nudged"]
    changed = {key for key in before if before[key] != after[key]}
    assert changed == {(c, s) for c in ("Early", "Late") for s in ("Moved", "Nudged")}

    for name, rt in (("Early", 6.5), ("Late", 7.3)):
        eic_importer.regenerate_compound_eics(
            name,
            0.2,
            ["Moved", "Nudged"],
            retention_time={"Moved": rt + 0.3, "Nudged": rt + 0.05},
        )
    assert after == _rows()


def test_one_unreadable_window_fails_only_its_compound(session, monkeypatch):
    before = _rows()
    counted = eic_importer.read_cdf_file

    def late_part_unreadable(path, rt_range):
        if path.stem == "Nudged" and rt_range[1] > 7.4:
            raise OSError("bad block")
        return counted(path, rt_range)

    monkeypatch.setattr(eic_importer, "read_cdf_file", late_part_unreadable)
    assert eic_importer.reextract_session_eics() == [
        "Late: Could not regenerate sample 'Nudged'. No changes were applied. bad block"
    ]
    after = _rows()
    assert after["Late", "Moved"] == before["Late", "Moved"]
    assert after["Early", "Moved"] != before["Early", "Moved"]


def test_a_missing_file_fails_each_compound_and_keeps_the_old_traces(session, tmp_path):
    before = _rows()
    (tmp_path / "Moved.cdf").unlink()
    assert eic_importer.reextract_session_eics() == [
        f"{name}: Cannot apply retention time {rt} min: CDF file not found for "
        "sample 'Moved'. No changes were applied."
        for name, rt in (("Early", "6.800"), ("Late", "7.600"))
    ]
    assert _rows() == before


def test_a_failed_write_keeps_that_compounds_old_traces(session):
    before = _rows()
    with database.get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER full BEFORE INSERT ON eic WHEN NEW.compound_name = 'Early' "
            "AND NEW.sample_name = 'Nudged' BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
    failed = eic_importer.reextract_session_eics()
    assert [message.split(":")[0] for message in failed] == ["Early"]
    after = _rows()
    assert after["Early", "Moved"] == before["Early", "Moved"]
    assert after["Late", "Moved"] != before["Late", "Moved"]
