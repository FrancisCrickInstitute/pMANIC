"""An error while saving or loading leaves what the user already had."""

import json
import sqlite3

import pytest

from manic.io import data_exporter
from manic.io.compounds_import import import_compound_excel
from manic.io.demo_dataset import generate_demo_dataset
from manic.io.eic_importer import import_eics
from manic.models.analysis import AnalysisMode
from manic.models.database import get_connection
from manic.models.peak_review import get_peak_reviews, set_peak_review
from manic.models.session_export import import_session_overrides
from manic.utils.atomic_write import atomic_write
from manic.validation.peak_verdict import PeakReview


def test_unreadable_file_refuses_the_whole_folder(empty_db):
    demo = generate_demo_dataset(AnalysisMode.LABELLED)
    import_compound_excel(demo.compound_list)
    (demo.directory / "zz_broken.cdf").write_bytes(b"broken")
    with pytest.raises((OSError, ValueError)):
        import_eics(demo.directory)
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 0


@pytest.mark.parametrize("name", ["tic_data", "ms_data"])
def test_failed_database_write_stops_the_import(name):
    demo = generate_demo_dataset(AnalysisMode.LABELLED)
    import_compound_excel(demo.compound_list)
    with get_connection() as conn:
        conn.execute(f"CREATE TRIGGER full BEFORE INSERT ON {name} BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    with pytest.raises(sqlite3.Error):
        import_eics(demo.directory)
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 0


def test_failed_write_keeps_the_old_file(tmp_path):
    path = tmp_path / "results.xlsx"
    path.write_text("old")
    with pytest.raises(OSError):
        with atomic_write(path) as partial:
            partial.write_text("half")
            raise OSError("No space left on device")
    assert path.read_text() == "old"
    assert list(tmp_path.glob(".results*")) == []
    with atomic_write(path) as partial:
        partial.write_text("new")
    assert path.read_text() == "new"


def test_failed_session_import_changes_nothing(tmp_path):
    with get_connection() as conn:
        conn.execute("INSERT INTO compounds (compound_name, retention_time, mass0) VALUES ('A', 1, 100)")
        conn.execute("INSERT INTO samples (sample_name) VALUES ('s')")
    set_peak_review("A", "s", PeakReview.ACCEPTED)
    session = {
        "compounds": [{"compound_name": "A", "deleted": 1}],
        "peak_reviews": [{"compound_name": "A", "sample_name": "s", "review": "rejected"}],
        "session_overrides": [{"compound_name": "A", "sample_name": "s", "retention_time": 1.1}],
    }
    path = tmp_path / "session.json"
    path.write_text(json.dumps(session))
    assert import_session_overrides(str(path)) == (False, False)
    assert get_peak_reviews() == {("A", "s"): PeakReview.ACCEPTED}
    with get_connection() as conn:
        assert conn.execute("SELECT deleted FROM compounds").fetchone()[0] == 0


def test_review_is_saved_for_every_sample_or_none():
    with get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER full BEFORE INSERT ON peak_review WHEN NEW.sample_name = 'b' "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
    with pytest.raises(sqlite3.Error):
        set_peak_review("A", ["a", "b"], PeakReview.REJECTED)
    assert get_peak_reviews() == {}


def test_a_sheet_that_fails_fails_the_export(tmp_path, monkeypatch):
    demo = generate_demo_dataset(AnalysisMode.LABELLED)
    import_compound_excel(demo.compound_list)
    import_eics(demo.directory)

    def fail(*args, **kwargs):
        raise RuntimeError("cannot write this sheet")

    monkeypatch.setattr(data_exporter.sheet_carbon_enrichment, "write", fail)
    with pytest.raises(RuntimeError):
        data_exporter.DataExporter("labelled").export_to_excel(
            str(tmp_path / "out.xlsx"), include_carbon_enrichment=True
        )


def test_export_blocked_at_the_last_step_leaves_no_changelog(tmp_path, monkeypatch):
    """As on Windows when the old workbook is open in Excel."""
    demo = generate_demo_dataset(AnalysisMode.LABELLED)
    import_compound_excel(demo.compound_list)
    import_eics(demo.directory)

    def locked(*args):
        raise PermissionError("in use")

    monkeypatch.setattr("os.replace", locked)
    with pytest.raises(PermissionError):
        data_exporter.DataExporter("labelled").export_to_excel(str(tmp_path / "out.xlsx"))
    assert [p.name for p in tmp_path.iterdir() if "changelog" in p.name or "out" in p.name] == []
