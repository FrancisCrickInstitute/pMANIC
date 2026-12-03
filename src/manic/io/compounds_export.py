"""Export active compounds to a re-importable compound-list workbook (.xlsx)."""

from __future__ import annotations

import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

import xlsxwriter

from manic.models.analysis import AnalysisMode
from manic.models.database import get_connection
from manic.models.session_activity import (
    CompoundWindowSummary,
    format_window_value,
    get_effective_compound_window_summaries,
)

LABELLED_HEADERS = (
    "name",
    "tR",
    "Mass0",
    "lOffset",
    "rOffset",
    "LabelAtoms",
    "Formula",
    "LabelType",
    "TBDMS",
    "MeOX",
    "Me",
    "Amount in StdMix",
    "Int Std amount",
    "MM Files",
)

UNLABELLED_HEADERS = (
    "name",
    "tR",
    "lOffset",
    "rOffset",
    "QIon",
    "QualifierIon1",
    "Qualifier 1 Ratio",
    "Qualifier 1 Tolerance",
    "QualifierIon2",
    "Qualifier 2 Ratio",
    "Qualifier 2 Tolerance",
    "tR Window",
    "Amount in StdMix",
    "Int Std amount",
    "MM Files",
)


@dataclass(frozen=True, slots=True)
class CompoundListExportResult:
    filepath: Path
    compound_count: int
    differing_compounds: tuple[tuple[str, CompoundWindowSummary], ...]


def _write_cell(worksheet, row: int, col: int, value) -> None:
    if value is None:
        return
    if isinstance(value, str):
        # write_string prevents names, formulas, or MM patterns starting with = + - @ becoming formulas.
        worksheet.write_string(row, col, value)
    else:
        worksheet.write(row, col, value)


def _labelled_row(row: sqlite3.Row, summary: CompoundWindowSummary) -> tuple:
    return (
        row["compound_name"],
        summary.retention_time.median,
        row["mass0"],
        summary.loffset.median,
        summary.roffset.median,
        int(row["label_atoms"] or 0),
        row["formula"],
        row["label_type"] if row["label_type"] is not None else "C",
        int(row["tbdms"] or 0),
        int(row["meox"] or 0),
        int(row["me"] or 0),
        row["amount_in_std_mix"],
        row["int_std_amount"],
        row["mm_files"],
    )


def _unlabelled_row(
    row: sqlite3.Row,
    summary: CompoundWindowSummary,
    ions: list[sqlite3.Row],
) -> tuple:
    name = row["compound_name"]
    quant = next((ion for ion in ions if ion["role"] == "quantifier"), None)
    qualifiers = [ion for ion in ions if ion["role"] == "qualifier"]
    qual1 = next((ion for ion in qualifiers if ion["ordinal"] == 1), None)
    qual2 = next((ion for ion in qualifiers if ion["ordinal"] == 2), None)
    extra = [ion for ion in qualifiers if ion["ordinal"] not in (1, 2)]
    if quant is None or qual1 is None:
        raise ValueError(
            f"Compound '{name}' is missing required quantifier or qualifier 1 ion definitions."
        )
    if extra:
        raise ValueError(
            f"Compound '{name}' has unsupported qualifier ordinals "
            f"{[ion['ordinal'] for ion in extra]}; the compound list format supports QualifierIon1 and QualifierIon2 only."
        )
    return (
        name,
        summary.retention_time.median,
        summary.loffset.median,
        summary.roffset.median,
        quant["mz"],
        qual1["mz"],
        qual1["expected_ratio"],
        qual1["ratio_tolerance"],
        qual2["mz"] if qual2 is not None else None,
        qual2["expected_ratio"] if qual2 is not None else None,
        qual2["ratio_tolerance"] if qual2 is not None else None,
        row["rt_tolerance"],
        row["amount_in_std_mix"],
        row["int_std_amount"],
        row["mm_files"],
    )


def export_compound_list(
    filepath: str | Path,
    analysis_mode: AnalysisMode | str = AnalysisMode.LABELLED,
    *,
    connection: sqlite3.Connection | None = None,
) -> CompoundListExportResult:
    """Write active compounds to an .xlsx file that import_compound_excel can re-import.

    tR, lOffset and rOffset are written as the medians across active samples from the
    shared window-summary helper. All other columns come from compounds and compound_ions.
    """
    path = Path(filepath)
    mode = AnalysisMode.coerce(analysis_mode)

    conn_ctx = nullcontext(connection) if connection is not None else get_connection()
    with conn_ctx as conn:
        compound_rows = conn.execute(
            """
            SELECT compound_name, retention_time, loffset, roffset, mass0, label_atoms,
                   rt_tolerance, formula, label_type, tbdms, meox, me,
                   amount_in_std_mix, int_std_amount, mm_files
            FROM compounds
            WHERE deleted = 0
            ORDER BY id
            """
        ).fetchall()
        summaries = get_effective_compound_window_summaries(connection=conn)

        ions_by_compound: dict[str, list[sqlite3.Row]] = {}
        if mode is AnalysisMode.UNLABELLED:
            ion_rows = conn.execute(
                """
                SELECT ci.compound_name, ci.role, ci.ordinal, ci.mz,
                       ci.expected_ratio, ci.ratio_tolerance
                FROM compound_ions ci
                JOIN compounds c ON c.compound_name = ci.compound_name AND c.deleted = 0
                ORDER BY c.id,
                         CASE ci.role WHEN 'quantifier' THEN 0 ELSE 1 END,
                         ci.ordinal
                """
            ).fetchall()
            for ion in ion_rows:
                ions_by_compound.setdefault(ion["compound_name"], []).append(ion)

    headers = UNLABELLED_HEADERS if mode is AnalysisMode.UNLABELLED else LABELLED_HEADERS
    rows_to_write: list[tuple] = []
    differing: list[tuple[str, CompoundWindowSummary]] = []

    for comp in compound_rows:
        name = comp["compound_name"]
        summary = summaries[name]
        if summary.has_differences:
            differing.append((name, summary))
        if mode is AnalysisMode.UNLABELLED:
            rows_to_write.append(
                _unlabelled_row(comp, summary, ions_by_compound.get(name, []))
            )
        else:
            rows_to_write.append(_labelled_row(comp, summary))

    workbook = None
    try:
        workbook = xlsxwriter.Workbook(str(path))
        worksheet = workbook.add_worksheet("Compounds")
        for col, header in enumerate(headers):
            worksheet.write_string(0, col, header)
        for row_idx, values in enumerate(rows_to_write, start=1):
            for col, value in enumerate(values):
                _write_cell(worksheet, row_idx, col, value)
        workbook.close()
        workbook = None
    except Exception:
        if workbook is not None:
            try:
                workbook.close()
            except Exception:
                pass
        path.unlink(missing_ok=True)
        raise

    return CompoundListExportResult(
        filepath=path,
        compound_count=len(rows_to_write),
        differing_compounds=tuple(differing),
    )


def format_compound_list_export_message(
    result: CompoundListExportResult,
) -> tuple[str, str]:
    """Build (text, informative_text) for the compound-list export result dialogue."""
    plural = "" if result.compound_count == 1 else "s"
    text = f"Exported {result.compound_count} compound{plural} to {result.filepath.name}."

    parts: list[str] = []
    if result.differing_compounds:
        lines = [
            "Samples had different window settings for these compounds, so the median was written:"
        ]
        for name, summary in result.differing_compounds:
            fields: list[str] = []
            for label, field_summary in (
                ("tR", summary.retention_time),
                ("lOffset", summary.loffset),
                ("rOffset", summary.roffset),
            ):
                if field_summary.differs:
                    lo = format_window_value(field_summary.minimum)
                    hi = format_window_value(field_summary.maximum)
                    fields.append(f"{label} {lo} to {hi}")
            lines.append(f"• {name} ({', '.join(fields)})")
        parts.append("\n".join(lines))

    parts.append(
        "Baseline correction, deconvolution settings, and per-sample settings "
        "are not included in a compound list. Use File > Export Session... to keep them."
    )
    return text, "\n\n".join(parts)
