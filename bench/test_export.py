from __future__ import annotations

import time

from openpyxl import load_workbook
from test_plot import _clear_fit_caches

from manic.io.data_exporter import DataExporter
from manic.io.sample_reader import list_active_samples
from manic.processors.fit_prefetch import pool_worker_count, reset_pool, start_pool


def _fresh_workers() -> None:
    """The workers keep the fits of an earlier round, so give each round new, started ones.
    Fits another bench left in this process would be reused too."""
    _clear_fit_caches()
    reset_pool(start_pool())
    list(start_pool().map(time.sleep, [0.5] * pool_worker_count()))


def test_export(case, db, benchmark, repeat, tmp_path):
    def export():
        exporter = DataExporter(case.mode)
        exporter.set_internal_standard(case.internal_standard)
        exporter.set_use_legacy_integration(False)
        path = tmp_path / "out.xlsx"
        exporter.export_to_excel(path, include_carbon_enrichment=case.labelled)
        return path

    path = benchmark.pedantic(export, setup=_fresh_workers, rounds=repeat)
    wb = load_workbook(path, read_only=True)
    try:
        assert {"Raw Values", "Abundances"} <= set(wb.sheetnames)
        expected_samples = set(list_active_samples())
        exported = {}
        for row in wb["Abundances"].iter_rows(values_only=True):
            if len(row) > 1 and row[1] in expected_samples:
                exported[row[1]] = row[2:]
        assert set(exported) == expected_samples
        for sample, values in exported.items():
            numeric = [
                float(value) for value in values if isinstance(value, (int, float))
            ]
            assert numeric and any(value > 0 for value in numeric), sample
    finally:
        wb.close()
