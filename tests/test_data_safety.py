"""An error while saving or loading leaves what the user already had."""

import pytest

from manic.io.compounds_import import import_compound_excel
from manic.io.demo_dataset import generate_demo_dataset
from manic.io.eic_importer import import_eics
from manic.models.analysis import AnalysisMode
from manic.models.database import get_connection


def test_unreadable_file_refuses_the_whole_folder(empty_db):
    demo = generate_demo_dataset(AnalysisMode.LABELLED)
    import_compound_excel(demo.compound_list)
    (demo.directory / "zz_broken.cdf").write_bytes(b"broken")
    with pytest.raises((OSError, ValueError)):
        import_eics(demo.directory)
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 0
