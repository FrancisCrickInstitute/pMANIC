"""M3: import, first plot and workbook export of one large study.

    scaling.py labelled|unlabelled DATA_DIR

Prints wall seconds per stage and the peak resident memory of this process and
its fit workers together.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _tree_rss_mb() -> float:
    """Shared pages count once per process, so this can only overstate the total."""
    children: dict[int, list[int]] = {}
    rss: dict[int, int] = {}
    page = os.sysconf("SC_PAGE_SIZE")
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                parent = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[1])
                rss[int(entry.name)] = int((entry / "statm").read_text().split()[1]) * page
            except (OSError, IndexError, ValueError):
                continue
            children.setdefault(parent, []).append(int(entry.name))
    total, todo = 0, [os.getpid()]
    while todo:
        pid = todo.pop()
        total += rss.get(pid, 0)
        todo += children.get(pid, [])
    return total / 2**20


def _worker_pid() -> int:
    time.sleep(0.05)
    return os.getpid()


def main() -> None:
    import conftest
    from openpyxl import load_workbook
    from PySide6.QtWidgets import QApplication, QMessageBox
    from test_plot import _assert_grid, _make_window

    from manic.io.compounds_import import import_compound_excel
    from manic.io.data_exporter import DataExporter
    from manic.io.eic_importer import import_eics
    from manic.models import database
    from manic.processors import rust_fitter
    from manic.processors.fit_prefetch import pool_worker_count, start_pool

    assert rust_fitter.is_available(), "build the Rust fitter first"
    case, data = conftest.CASES[sys.argv[1]], Path(sys.argv[2])
    conftest.BENCH_DATA = data.parent
    config = conftest.BenchConfig(False, case.manifest["seed"], case.n_samples, case.manifest["scan_dt_s"])
    assert conftest.corpus_matches(case, config), f"{data} is not what the generator writes, delete it"
    # A killed run leaves its study behind; only one runs at a time.
    for stale in data.parent.glob("scratch-*"):
        shutil.rmtree(stale)
    failures: list[str] = []

    def report(kind, exc, tb):
        failures.append(f"{kind.__name__}: {exc}")
        sys.__excepthook__(kind, exc, tb)

    sys.excepthook = report
    QMessageBox.exec = lambda box: failures.append(f"message box: {box.text()}")
    QMessageBox.warning = lambda _parent, title, text, *a: failures.append(f"{title}: {text}")
    peak = [0.0]
    done = threading.Event()

    def watch():
        while not done.wait(0.05):
            peak[0] = max(peak[0], _tree_rss_mb())

    watcher = threading.Thread(target=watch)
    watcher.start()
    times = {}
    with tempfile.TemporaryDirectory(prefix="scratch-", dir=data.parent) as scratch:
        database.DB_FILE = Path(scratch) / "study.db"
        database.init_db()
        app = QApplication([])
        import_compound_excel(data / "compounds.csv", case.mode)

        start = time.perf_counter()
        import_eics(data, mass_tol=0.2, rt_window=0.2)
        times["import"] = time.perf_counter() - start

        # Workers that are still importing would add a fixed cost to the first plot.
        pool, ready = start_pool(), set()
        while len(ready) < pool_worker_count():
            ready |= {f.result() for f in [pool.submit(_worker_pid) for _ in range(pool_worker_count())]}
        window, names, samples = _make_window(case, app, plot=False)
        start = time.perf_counter()
        window.on_plot_button(names[0], samples)
        app.processEvents()
        times["first_plot"] = time.perf_counter() - start
        assert len(samples) == case.n_samples
        _assert_grid(window, case, names[0])

        exporter = DataExporter(case.mode)
        exporter.set_internal_standard(case.internal_standard)
        start = time.perf_counter()
        assert exporter.export_to_excel(str(Path(scratch) / "study.xlsx"))
        times["export"] = time.perf_counter() - start
        book = load_workbook(Path(scratch) / "study.xlsx", read_only=True)
        rows = [row[1] for row in book["Raw Values"].iter_rows(values_only=True)]
        assert set(samples) <= set(rows) and "Abundances" in book.sheetnames
        book.close()
        assert not failures, failures
        window._skip_close_guard = True
        window.close()
        done.set()
        watcher.join()
        database._close_cached_connection()
    print("RESULT " + json.dumps({
        "samples": len(samples),
        "seconds": {k: round(v, 3) for k, v in times.items()},
        "peak_rss_mb": round(peak[0]),
    }))


if __name__ == "__main__":  # the fit workers import this file again
    main()
