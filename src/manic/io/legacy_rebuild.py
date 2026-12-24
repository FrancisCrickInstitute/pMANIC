from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import xlsxwriter

from manic.io.compound_reader import Compound
from manic.io.compounds_import import (
    CompoundRow,
    blank_cells_as_missing,
    require_unique_names,
    validation_reasons,
)
from manic.io.legacy_raw_values_reader import read_raw_values_workbook
from manic.io.in_memory_provider import InMemoryDataProvider
from manic.processors.eic_correction_manager import uncorrectable_reason
from manic.utils.atomic_write import atomic_write
import pandas as pd

from manic.sheet_generators import (
    raw_values as sheet_raw_values,
    corrected_values as sheet_corrected_values,
    isotope_ratios as sheet_isotope_ratios,
    label_incorporation as sheet_label_incorporation,
    abundances as sheet_abundances,
)

logger = logging.getLogger(__name__)


def _read_compounds_as_dicts(filepath: str) -> list[dict]:
    """
    Read compounds spreadsheet into a list of dicts without writing to DB.
    Mirrors columns used by sheet writers and calibration helpers.
    """
    path = filepath
    if filepath.lower().endswith('.xlsx'):
        df = pd.read_excel(path, engine='openpyxl')
    elif filepath.lower().endswith('.xls'):
        df = pd.read_excel(path, engine='xlrd')
    else:
        df = pd.read_csv(path)

    df = blank_cells_as_missing(df)
    # Normalize columns to lower-case, strip
    df.columns = [c.strip().lower() for c in df.columns]

    # Required minimal columns
    required = {"name", "tr", "mass0", "loffset", "roffset", "labelatoms"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError("Needs a labelled compound list, with mass0 and labelAtoms columns.")

    # Rows without a name are notes or spacing, as in the compound list import.
    df = df[df["name"].notna()]

    out: list[dict] = []
    errors: list[str] = []
    for idx, row in df.iterrows():
        where = f"row {idx + 2} ({row['name']})"
        try:
            # Optional fields
            def get_opt(key, default=None):
                return (row[key] if key in row and pd.notna(row[key]) else default)

            compound = {
                'compound_name': str(row['name']).strip(),
                'retention_time': float(row['tr']),
                'mass0': float(row['mass0']),
                'loffset': float(row['loffset']),
                'roffset': float(row['roffset']),
                'label_atoms': row['labelatoms'],
                'formula': get_opt('formula'),
                'label_type': get_opt('labeltype', 'C') or 'C',
                'tbdms': get_opt('tbdms', 0),
                'meox': get_opt('meox', 0),
                'me': get_opt('me', 0),
                'amount_in_std_mix': float(get_opt('amountinstdmix', None)) if pd.notna(get_opt('amountinstdmix', float('nan'))) else None,
                'int_std_amount': float(get_opt('intstdamount', None)) if pd.notna(get_opt('intstdamount', float('nan'))) else None,
                'mm_files': get_opt('mmfiles', None),
            }
            # The same checks as the compound list import; a refused row is never skipped.
            checked = CompoundRow(**compound)
            compound.update({k: getattr(checked, k) for k in ("label_atoms", "label_type", "tbdms", "meox", "me")})
            out.append(compound)
        except (TypeError, ValueError) as exc:
            errors.append(f"{where}: {validation_reasons(exc)}")
    if errors:
        raise ValueError("Invalid compound data:\n" + "\n".join(errors))
    require_unique_names([c['compound_name'] for c in out], Path(filepath))
    return out


def rebuild_export_from_files(
    compounds_file: str,
    raw_values_file: str,
    output_path: str,
    *,
    internal_standard: Optional[str] = None,
    use_legacy_integration: bool = False,
    progress_callback=None,
) -> bool:
    """
    Build a full MANIC export workbook from a compounds list and a Raw Values workbook.
    """
    # Parse inputs
    compounds = _read_compounds_as_dicts(compounds_file)
    samples, raw_data = read_raw_values_workbook(raw_values_file)

    # The reader gives every sample the same columns, so any sample shows the count.
    if not samples:
        raise ValueError("The Raw Values workbook contains no samples.")
    first = raw_data[samples[0]]
    absent = [c['compound_name'] for c in compounds if c['compound_name'] not in first]
    if absent:
        raise ValueError("Not in the Raw Values workbook: " + ", ".join(absent))
    mismatched = []
    for comp in compounds:
        name, expected = comp['compound_name'], comp['label_atoms'] + 1
        if len(first[name]) != expected:
            mismatched.append(f"{name} (expected {expected}, found {len(first[name])})")
    if mismatched:
        raise ValueError(
            "The Raw Values workbook needs label atoms + 1 isotopologue columns for each compound: "
            + ", ".join(mismatched)
        )

    uncorrectable = []
    for comp in compounds:
        reason = uncorrectable_reason(
            Compound(
                compound_name=comp["compound_name"],
                retention_time=comp["retention_time"],
                loffset=comp["loffset"],
                roffset=comp["roffset"],
                label_atoms=comp["label_atoms"],
                mass0=comp["mass0"],
                formula=comp.get("formula"),
                label_type=comp.get("label_type") or "C",
                tbdms=comp.get("tbdms") or 0,
                meox=comp.get("meox") or 0,
                me=comp.get("me") or 0,
            )
        )
        if reason is not None:
            uncorrectable.append(f"{comp['compound_name']} ({reason})")
    if uncorrectable:
        raise ValueError(
            "Natural abundance correction failed for: " + ", ".join(uncorrectable)
        )

    provider = InMemoryDataProvider(compounds, samples, raw_data, use_legacy_integration=use_legacy_integration)

    # Lightweight exporter-like context (only needs internal_standard_compound)
    exporter_ctx = SimpleNamespace(internal_standard_compound=internal_standard)

    with atomic_write(output_path) as partial, xlsxwriter.Workbook(str(partial), {
        'constant_memory': True,
        'use_zip64': True,
    }) as workbook:
        # Sheets with progress segments
        if progress_callback:
            progress_callback(0)

        sheet_raw_values.write(workbook, exporter_ctx, progress_callback, 0, 20, provider=provider)
        sheet_corrected_values.write(workbook, exporter_ctx, progress_callback, 20, 40, provider=provider)
        sheet_isotope_ratios.write(workbook, exporter_ctx, progress_callback, 40, 60, provider=provider)
        sheet_label_incorporation.write(workbook, exporter_ctx, progress_callback, 60, 80, provider=provider)
        sheet_abundances.write(workbook, exporter_ctx, progress_callback, 80, 100, provider=provider)

    if progress_callback:
        progress_callback(100)
    return True

