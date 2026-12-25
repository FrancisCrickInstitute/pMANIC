"""M9: a crash or a failed write never costs the user stored work.

Crashes are real: a child process kills itself with SIGKILL at a chosen point.
Each check then opens what is left, as the user would.
"""

from __future__ import annotations

import json
import shutil
import signal
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from conftest import MODES, import_demo, table
from openpyxl import load_workbook

from manic.io import data_exporter
from manic.io.compounds_export import LABELLED_HEADERS, write_compound_list_workbook
from manic.io.compounds_import import import_compound_excel
from manic.io.data_exporter import DataExporter
from manic.io.demo_dataset import DEMO_SAMPLES, generate_demo_dataset
from manic.io.eic_importer import import_eics
from manic.io.list_compound_names import list_compound_names
from manic.models import database
from manic.models.peak_review import get_peak_reviews, set_peak_review
from manic.models.session_export import export_session_method, import_session_overrides
from manic.validation.peak_verdict import PeakReview

LABELLED = MODES[0]

CHILD = """
import os, signal, sys
from pathlib import Path
from manic.models import database
database.DB_FILE = Path(sys.argv[1])

def die_on_call(owner, name, nth):
    real, calls = getattr(owner, name), []
    def wrapped(*args, **kwargs):
        calls.append(1)
        if len(calls) == nth:
            os.kill(os.getpid(), signal.SIGKILL)
        return real(*args, **kwargs)
    setattr(owner, name, wrapped)

def die_on_sql(text, nth):
    # Kill the process as SQLite starts the nth statement holding text, whoever runs it.
    import sqlite3
    real, seen = sqlite3.connect, []
    def trace(sql):
        if text in " ".join(sql.split()):
            seen.append(1)
            if len(seen) == nth:
                os.kill(os.getpid(), signal.SIGKILL)
    def connect(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.set_trace_callback(trace)
        return conn
    sqlite3.connect = connect

def fill_disk(size, deadly):
    # Let no file grow past size: the write fails, or kills the process midway.
    import resource
    sys.dont_write_bytecode = True
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL if deadly else signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
"""


def crash(code: str, *args, end=-signal.SIGKILL) -> str:
    """Run ``code`` in a child that must end with ``end``; what it printed first."""
    child = subprocess.run(
        [sys.executable, "-c", CHILD + code, str(database.DB_FILE), *map(str, args)],
        capture_output=True, text=True, timeout=120,
    )
    assert child.returncode == end, child.stderr[-2000:]
    database._close_cached_connection()
    return child.stdout


def check_database(faults, when) -> None:
    result = table("PRAGMA integrity_check")
    if result != [("ok",)]:
        faults.append(f"{when}: integrity_check says {result[:3]}")
    broken = table("PRAGMA foreign_key_check")
    if broken:
        faults.append(f"{when}: {len(broken)} rows point at nothing")


def check_import(faults, when) -> None:
    """Every stored sample is whole, once."""
    compounds = len(list_compound_names())
    rows = table("SELECT s.sample_name, COUNT(e.id) FROM samples s LEFT JOIN eic e USING (sample_name) GROUP BY 1")
    faults.extend(f"{when}: {name} has {n} chromatograms, not {compounds}" for name, n in rows if n != compounds)


def reviews() -> dict:
    return {key: review.value for key, review in get_peak_reviews().items()}


@pytest.mark.parametrize("point", ["INTO samples 2", "INTO tic_data 1", "INTO ms_data 6", "INTO eic 6", "read_cdf_file 3"])
def test_crash_during_import(point, faults):
    demo = generate_demo_dataset(LABELLED)
    import_compound_excel(demo.compound_list, LABELLED)
    where, nth = point.rsplit(" ", 1)
    crash(
        "import manic.io.eic_importer as m\n"
        + (f"die_on_sql('{where}', {nth})\n" if "INTO" in where else f"die_on_call(m, '{where}', {nth})\n") +
        "m.import_eics(sys.argv[2])",
        demo.directory,
    )
    check_database(faults, "after the crash")
    check_import(faults, "after the crash")
    import_eics(demo.directory)
    check_import(faults, "after importing again")
    if len(table("SELECT * FROM samples")) != len(DEMO_SAMPLES):
        faults.append("importing again did not give every sample")


def test_failed_import_leaves_nothing_behind(monkeypatch, faults):
    """One unreadable file refuses the folder; the repaired folder then imports whole."""
    demo = generate_demo_dataset(LABELLED)
    import_compound_excel(demo.compound_list, LABELLED)
    # iterdir() order is the disk's, so fix it: the bad file comes last.
    real = Path.iterdir
    monkeypatch.setattr(Path, "iterdir", lambda self: iter(sorted(real(self))))
    bad = demo.directory / f"{sorted(DEMO_SAMPLES)[-1]}.cdf"
    shutil.copyfile(bad, bad.with_suffix(".good"))
    bad.write_bytes(b"broken")
    with pytest.raises((ValueError, OSError)):
        import_eics(demo.directory)
    left = table("SELECT sample_name FROM samples")
    if left:
        faults.append(f"the failed import left {len(left)} samples behind")
    shutil.move(bad.with_suffix(".good"), bad)
    import_eics(demo.directory)
    check_import(faults, "after importing the repaired folder")


def test_crash_while_saving_reviews(faults):
    import_demo(LABELLED)
    out = crash(
        "from manic.models.peak_review import set_peak_review\n"
        "from manic.validation.peak_verdict import PeakReview\n"
        "from manic.io.list_compound_names import list_compound_names\n"
        "from manic.io.sample_reader import list_active_samples\n"
        "keys = [(c, s) for c in list_compound_names() for s in list_active_samples()]\n"
        "for i, (c, s) in enumerate(keys * 3):\n"
        "    review = list(PeakReview)[i % 2]\n"
        "    set_peak_review(c, s, review)\n"
        "    print(c, s, review.value, sep='|', flush=True)\n"
        "    if i == 40: os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    saved = {tuple(line.split("|")[:2]): line.split("|")[2] for line in out.splitlines()}
    assert len(saved) == 16
    check_database(faults, "after the crash")
    lost = {key for key, value in saved.items() if reviews().get(key) != value}
    faults.extend(f"lost a saved review: {key}" for key in sorted(lost))


def test_review_that_cannot_be_saved(open_window, boxes, faults, uncaught):
    """A refused write is reported, and the tiles keep showing what is stored."""
    import_demo(LABELLED)
    window = open_window(LABELLED)
    window.toolbar.update_compound_list(list_compound_names())
    window.toolbar.update_sample_list(list(DEMO_SAMPLES))
    view = window.graph_view
    trigger = "CREATE TRIGGER full BEFORE INSERT ON peak_review WHEN NEW.sample_name = '{}' " \
              "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    with database.get_connection() as conn:
        conn.execute(trigger.format(DEMO_SAMPLES[2]))
    view.select_all_plots()
    boxes.clear()
    view.toggle_peak_review(view._current_plots[0], PeakReview.REJECTED)
    if not boxes:
        faults.append("no message when a review could not be saved")
    stored = {sample for _, sample in reviews()}
    shown = {p.sample_name for p in view._current_plots if view._review_for_plot(p) is PeakReview.REJECTED}
    if shown != stored:
        faults.append(f"tiles show reviews for {sorted(shown)}, the database has {sorted(stored)}")
    if stored and len(stored) < len(DEMO_SAMPLES):
        faults.append(f"one command saved {len(stored)} of {len(DEMO_SAMPLES)} reviews")


# ---- Session files -----------------------------------------------------------


def _reviewed_session(tmp_path) -> Path:
    """A saved session with one row in every table a session import writes."""
    import_demo(LABELLED)
    set_peak_review("Demo Lactate", DEMO_SAMPLES[0], PeakReview.REJECTED)
    with database.get_connection() as conn:
        for sql in (
            "INSERT INTO sample_note (compound_name, sample_name, note) VALUES (?, ?, 'check')",
            "INSERT INTO sample_fit_type (compound_name, sample_name, fit_type) VALUES (?, ?, 'emg')",
            "INSERT INTO session_activity (compound_name, sample_name, retention_time, loffset, roffset)"
            " VALUES (?, ?, 2.0, 0.1, 0.1)",
        ):
            conn.execute(sql, ("Demo Lactate", DEMO_SAMPLES[0]))
    assert export_session_method(str(tmp_path / "s.json"), LABELLED)
    return tmp_path / "manic_session_export" / "s.json"


def _readable(path) -> bool:
    try:
        return "peak_reviews" in json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False


@pytest.mark.parametrize("how", ["failed", "crashed"])
def test_interrupted_session_export_keeps_the_old_file(how, tmp_path, faults):
    path = _reviewed_session(tmp_path)
    out = crash(
        "from manic.models.session_export import export_session_method\n"
        "held = database.get_connection(); held.__enter__().execute('SELECT 1 FROM compounds').fetchall()\n"
        f"fill_disk(512, {how == 'crashed'})\n"
        "print(export_session_method(sys.argv[2]))",
        tmp_path / "s.json",
        end=-signal.SIGXFSZ if how == "crashed" else 0,
    )
    if how == "failed" and out.strip() != "False":
        faults.append(f"a failed session export returned {out.strip()}")
    if not _readable(path):
        faults.append(f"a {how} session export destroyed the saved session")


SESSION_TABLES = ["peak_review", "sample_fit_type", "sample_note", "session_activity"]


def _other_session(tmp_path) -> Path:
    """A session whose import would replace the reviews in the open database."""
    path = _reviewed_session(tmp_path)
    set_peak_review("Demo Lactate", DEMO_SAMPLES[0], PeakReview.ACCEPTED)
    set_peak_review("Demo Lactate", DEMO_SAMPLES[1], PeakReview.REJECTED)
    return path


@pytest.mark.parametrize("name", SESSION_TABLES)
def test_failed_session_import_keeps_reviews(name, tmp_path, faults):
    path = _other_session(tmp_path)
    before = reviews()
    with database.get_connection() as conn:
        conn.execute(f"CREATE TRIGGER full BEFORE INSERT ON {name} BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    ok, _ = import_session_overrides(str(path), LABELLED)
    if ok:
        faults.append(f"a failure to write {name} was reported as success")
    if reviews() != before:
        faults.append(f"a failure to write {name} lost saved reviews: {before} became {reviews()}")


@pytest.mark.parametrize("name", SESSION_TABLES)
def test_crash_during_session_import(name, tmp_path, faults):
    path = _other_session(tmp_path)
    before = reviews()
    crash(
        "from manic.models.session_export import import_session_overrides\n"
        f"die_on_sql('INTO {name}', 1)\n"
        "import_session_overrides(sys.argv[2])",
        path,
    )
    check_database(faults, f"after a crash writing {name}")
    if reviews() != before:
        faults.append(f"a crash writing {name} lost saved reviews: {before} became {reviews()}")


# ---- Workbooks ---------------------------------------------------------------


def _whole(path) -> bool:
    try:
        return load_workbook(path).sheetnames[0] == "Raw Values"
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return False


def _check_kept(path, before, how, faults) -> None:
    if not path.exists():
        faults.append(f"{how} deleted the previous export")
    elif path.read_bytes() != before:
        faults.append(f"{how} replaced the previous export" + ("" if _whole(path) else " with a broken file"))
    left = [p.name for p in path.parent.iterdir() if p != path and not p.name.startswith("changelog")]
    if left:
        faults.append(f"{how} left {left} behind")


@pytest.fixture
def exported(tmp_path):
    import_demo(LABELLED)
    folder = tmp_path / "out"
    folder.mkdir()
    path = folder / "results.xlsx"
    assert DataExporter(LABELLED).export_to_excel(str(path))
    assert _whole(path)
    return path


def test_failed_export_keeps_the_old_workbook(exported, monkeypatch, faults):
    before = exported.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr(data_exporter.sheet_notes, "write", fail)
    with pytest.raises(OSError):
        DataExporter(LABELLED).export_to_excel(str(exported))
    _check_kept(exported, before, "a failed export", faults)


def test_cancelled_export_keeps_the_old_workbook(exported, faults):
    before = exported.read_bytes()
    assert DataExporter(LABELLED).export_to_excel(str(exported), progress_callback=lambda percent: percent < 30) is False
    _check_kept(exported, before, "a cancelled export", faults)


def test_crash_during_export(exported, faults):
    before = exported.read_bytes()
    crash(
        "import zipfile\n"
        "die_on_call(zipfile.ZipFile, 'close', 1)\n"
        "from manic.io.data_exporter import DataExporter\n"
        "DataExporter('labelled').export_to_excel(sys.argv[2])",
        exported,
    )
    if not exported.exists() or exported.read_bytes() != before:
        faults.append("a crash during export destroyed the previous export")


def test_sheet_failure_is_not_a_success(exported, monkeypatch, faults):
    """A sheet that could not be written must not be missing from a "successful" export."""

    def fail(*args, **kwargs):
        raise RuntimeError("cannot write this sheet")

    for sheet, options in {
        "sheet_corrected_values": {}, "sheet_isotope_ratios": {}, "sheet_label_incorporation": {},
        "sheet_abundances": {}, "sheet_carbon_enrichment": {"include_carbon_enrichment": True},
    }.items():
        with monkeypatch.context() as patch:
            patch.setattr(getattr(data_exporter, sheet), "write", fail)
            try:
                DataExporter(LABELLED).export_to_excel(str(exported.with_name("new.xlsx")), **options)
            except RuntimeError:
                continue
            faults.append(f"{sheet} failed, and the export reported success")


def test_failed_compound_list_export_keeps_the_old_file(tmp_path, faults):
    path = tmp_path / "list.xlsx"
    write_compound_list_workbook(path, LABELLED_HEADERS, [("a", 1.0)])
    before = path.read_bytes()

    class Bad:
        def __str__(self):
            raise ValueError("cannot be written")

    with pytest.raises(Exception):
        write_compound_list_workbook(path, LABELLED_HEADERS, [("a", 1.0), ("b", Bad())])
    if not path.exists() or path.read_bytes() != before:
        faults.append("a failed compound list export destroyed the previous list")
