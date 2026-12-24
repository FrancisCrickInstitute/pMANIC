"""An error while saving or loading leaves what the user already had."""

import pytest

from manic.io.compounds_import import import_compound_excel
from manic.io.demo_dataset import generate_demo_dataset
from manic.io.eic_importer import import_eics
from manic.models.analysis import AnalysisMode
from manic.models.database import get_connection
from manic.utils.atomic_write import atomic_write


def test_unreadable_file_refuses_the_whole_folder(empty_db):
    demo = generate_demo_dataset(AnalysisMode.LABELLED)
    import_compound_excel(demo.compound_list)
    (demo.directory / "zz_broken.cdf").write_bytes(b"broken")
    with pytest.raises((OSError, ValueError)):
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
