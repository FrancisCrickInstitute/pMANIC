from __future__ import annotations

from typing import TYPE_CHECKING, Mapping

from manic.io.data_provider import DataProvider
from manic.models.session_activity import (
    FieldSummary,
    effective_tr_summaries,
    format_range,
)
from manic.validation.peak_verdict import PEAK_VERDICT_FILL, PeakVerdict

if TYPE_CHECKING:
    from xlsxwriter.format import Format

BASELINE_OFF_FONT_COLOR = "#1F5FBF"


def baseline_off_header(workbook):
    return workbook.add_format({"font_color": BASELINE_OFF_FONT_COLOR})


def peak_verdict_formats(workbook) -> dict[PeakVerdict, Format | None]:
    return {
        verdict: None if fill is None else workbook.add_format({"bg_color": fill})
        for verdict, fill in PEAK_VERDICT_FILL.items()
    }


def resolve_tr_summaries(compounds, provider, tr_summaries) -> Mapping[str, FieldSummary]:
    """Return the set-tR summary per compound for the two tR header rows."""
    if tr_summaries is not None:
        return tr_summaries
    if provider is None or isinstance(provider, DataProvider):
        return effective_tr_summaries()
    # A provider without the database (external-data rebuild) has no per-sample overrides.
    return {
        row["compound_name"]: FieldSummary.of([float(row["retention_time"] or 0)])
        for row in compounds
    }


def write_tr_rows(worksheet, start_row: int, compound_names, tr_summaries) -> None:
    """Write the 'tR set (median)' and 'tR set (min to max)' header rows."""
    summaries = [tr_summaries[name] for name in compound_names]
    # One whole row at a time: the workbook is written in constant-memory mode.
    worksheet.write(start_row, 0, "tR set (median)")
    worksheet.write(start_row, 1, None)
    for col, summary in enumerate(summaries, start=2):
        worksheet.write(start_row, col, summary.median)
    worksheet.write(start_row + 1, 0, "tR set (min to max)")
    worksheet.write(start_row + 1, 1, None)
    for col, summary in enumerate(summaries, start=2):
        worksheet.write(
            start_row + 1,
            col,
            format_range(summary) if summary.differs else summary.minimum,
        )
