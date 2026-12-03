from __future__ import annotations

import logging
from typing import List

from manic.models.database import get_connection
from manic.sheet_generators.formats import (
    baseline_off_header,
    peak_verdict_formats,
    resolve_window_summaries,
    write_tr_rows,
)
from manic.validation.peak_verdict import PeakVerdict

logger = logging.getLogger(__name__)


def write(
    workbook,
    exporter,
    progress_callback,
    start_progress: int,
    end_progress: int,
    *,
    provider=None,
    validation_data=None,
    window_summaries=None,
) -> None:
    """
    Write the 'Isotope Ratio' sheet (normalized corrected values that sum to 1.0).

    Extracted from DataExporter._export_isotope_ratios_sheet.
    """
    worksheet = workbook.add_worksheet('Isotope Ratio')
    verdict_formats = peak_verdict_formats(workbook)
    baseline_off_header_format = baseline_off_header(workbook)

    if provider is None:
        with get_connection() as conn:
            compounds_query = """
                SELECT compound_name, label_atoms, mass0, retention_time, mm_files, baseline_correction
                FROM compounds 
                WHERE deleted=0 
                ORDER BY id
            """
            compounds = list(conn.execute(compounds_query))
            samples: List[str] = [row['sample_name'] for row in 
                      conn.execute("SELECT sample_name FROM samples WHERE deleted=0 ORDER BY sample_name")]
    else:
        compounds = provider.get_all_compounds()
        samples = provider.get_all_samples()

    summaries = resolve_window_summaries(
        compounds, provider=provider, window_summaries=window_summaries
    )

    # Build column structure
    baseline_by_name = {
        (
            compound_row.get("compound_name")
            if isinstance(compound_row, dict)
            else compound_row["compound_name"]
        ): bool(
            compound_row.get("baseline_correction")
            if isinstance(compound_row, dict)
            else compound_row["baseline_correction"]
        )
        for compound_row in compounds
    }

    compound_names = []
    masses = []
    isotopes = []

    for compound_row in compounds:
        compound_name = compound_row['compound_name']
        label_atoms = compound_row['label_atoms'] or 0
        mass0 = compound_row['mass0'] or 0

        num_isotopologues = label_atoms + 1
        for isotope_idx in range(num_isotopologues):
            compound_names.append(compound_name)
            masses.append(mass0)
            isotopes.append(isotope_idx)

    # Headers
    worksheet.write(0, 0, 'Compound Name')
    worksheet.write(0, 1, None)
    for col, compound_name in enumerate(compound_names):
        baseline_flag = baseline_by_name.get(compound_name, True)
        header_fmt = None if baseline_flag else baseline_off_header_format
        worksheet.write(0, col + 2, compound_name, header_fmt)

    worksheet.write(1, 0, 'Mass')
    worksheet.write(1, 1, None)
    for col, mass in enumerate(masses):
        worksheet.write(1, col + 2, mass)

    worksheet.write(2, 0, 'Isotope')
    worksheet.write(2, 1, None)
    for col, isotope in enumerate(isotopes):
        worksheet.write(2, col + 2, isotope)

    write_tr_rows(worksheet, 3, compound_names, summaries)

    # Rows
    for sample_idx, sample_name in enumerate(samples):
        row = 5 + sample_idx
        worksheet.write(row, 0, None)
        worksheet.write(row, 1, sample_name)

        sample_data = (provider.get_sample_corrected_data(sample_name) if provider is not None
                       else exporter._get_sample_corrected_data(sample_name))

        col = 2
        for compound_row in compounds:
            compound_name = compound_row['compound_name']
            label_atoms = compound_row['label_atoms'] or 0
            num_isotopologues = label_atoms + 1

            if compound_name not in sample_data:
                if label_atoms == 0:
                    ratios = [0.0] * num_isotopologues
                else:
                    ratios = [None] * num_isotopologues
            else:
                isotopologue_data = sample_data[compound_name]
                total_area = sum(isotopologue_data)
                if total_area > 0:
                    ratios = [area / total_area for area in isotopologue_data]
                else:
                    ratios = [0.0] * num_isotopologues

            for isotope_idx in range(num_isotopologues):
                if isotope_idx < len(ratios):
                    ratio_value = ratios[isotope_idx]
                else:
                    ratio_value = None if label_atoms > 0 else 0.0
                
                fmt = None
                if validation_data and sample_name in validation_data:
                    fmt = verdict_formats[
                        validation_data[sample_name].get(compound_name, PeakVerdict.PASS)
                    ]
                worksheet.write(row, col, ratio_value, fmt)
                
                col += 1

        if progress_callback and (sample_idx + 1) % 5 == 0:
            progress = start_progress + (sample_idx + 1) / len(samples) * (end_progress - start_progress)
            progress_callback(int(progress))
