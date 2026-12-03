from __future__ import annotations

from typing import TYPE_CHECKING, Iterable, Mapping

from manic.models.session_activity import (
    CompoundWindowSummary,
    compound_window_summaries_from_rows,
    format_tr_range_cell,
    get_effective_compound_window_summaries,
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


def resolve_window_summaries(
    compounds: Iterable[object],
    *,
    provider=None,
    window_summaries: Mapping[str, CompoundWindowSummary] | None = None,
) -> Mapping[str, CompoundWindowSummary]:
    """Return effective window summaries, avoiding repeated queries when pre-fetched."""
    if window_summaries is not None:
        return window_summaries
    if provider is None:
        return get_effective_compound_window_summaries()
    getter = getattr(provider, "get_compound_window_summaries", None)
    if callable(getter):
        result = getter()
        if isinstance(result, dict):
            return result
    return compound_window_summaries_from_rows(compounds)


def write_tr_rows(
    worksheet,
    start_row: int,
    compound_names: Iterable[str],
    window_summaries: Mapping[str, CompoundWindowSummary],
) -> None:
    """Write the two set-tR header rows ('tR set (median)' and 'tR set (min to max)')."""
    names = list(compound_names)
    worksheet.write(start_row, 0, "tR set (median)")
    worksheet.write(start_row, 1, None)
    for col, name in enumerate(names):
        worksheet.write(start_row, col + 2, window_summaries[name].retention_time.median)

    worksheet.write(start_row + 1, 0, "tR set (min to max)")
    worksheet.write(start_row + 1, 1, None)
    for col, name in enumerate(names):
        worksheet.write(
            start_row + 1,
            col + 2,
            format_tr_range_cell(window_summaries[name].retention_time),
        )
