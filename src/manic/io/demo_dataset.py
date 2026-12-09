"""Generate a small synthetic demo dataset (CDF files and compound list) on the fly.

The labelled demo derives measured isotopologue envelopes from MANIC's own
natural-abundance matrix so peaks stay physically well behaved for UI
exploration. It is a walkthrough fixture only and never validates the corrector.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from manic.io.compounds_export import (
    LABELLED_HEADERS,
    UNLABELLED_HEADERS,
    write_compound_list_workbook,
)
from manic.models import database
from manic.models.analysis import AnalysisMode
from manic.processors.natural_abundance_correction import NaturalAbundanceCorrector

_DEMO_SEED = 1729
_SCAN_STEP_S = 0.5
_RUN_MINUTES = 4.6
_PEAK_SIGMA_MIN = 0.028
_BASELINE_COUNTS = 25.0
# M + 0.5 bins to M for every Settings mass tolerance from 0.01 to 1.00 Da.
_MASS_OFFSET_DA = 0.5
# A doublet's neighbour peak: minutes after the compound, and height relative to it.
_NEIGHBOUR_OFFSET_MIN = 0.085
_NEIGHBOUR_SCALE = 0.65

# Per-sample values in the signal builders below follow this order.
DEMO_SAMPLES = (
    "Demo_MM_01",
    "Demo_Control_01",
    "Demo_Treated_01",
    "Demo_Treated_02",
)
DEMO_INTERNAL_STANDARD = "Demo scyllo-Inositol (standard)"

# Columns match LABELLED_HEADERS in compounds_export.py. Analyte masses are 2TBDMS [M-57]+ ions.
# The standard is the scyllo-inositol TMS fragment listed in example_compounds_list.xls.
_LABELLED_ROWS: tuple[tuple, ...] = (
    (DEMO_INTERNAL_STANDARD, 1.0, 318.0, 0.12, 0.12, 0, "C13H30O3Si3", "C", 0, 0, 0, 1.0, 1.0, "*_MM_*"),
    ("Demo Lactate", 2.0, 261.0, 0.12, 0.12, 3, "C3H6O3", "C", 2, 0, 0, 5.0, None, "*_MM_*"),
    ("Demo Glycine (doublet)", 3.0, 246.0, 0.12, 0.12, 2, "C2H5NO2", "C", 2, 0, 0, 5.0, None, "*_MM_*"),
    ("Demo Succinate (low peak)", 4.0, 289.0, 0.12, 0.12, 4, "C4H6O4", "C", 2, 0, 0, 5.0, None, "*_MM_*"),
)

# Columns match UNLABELLED_HEADERS in compounds_export.py.
_UNLABELLED_ROWS: tuple[tuple, ...] = (
    (DEMO_INTERNAL_STANDARD, 1.0, 0.12, 0.12, 318.0, 217.0, 0.45, 0.20, 305.0, 0.25, 0.20, 0.10, 1.0, 1.0, "*_MM_*"),
    ("Demo Lactate", 2.0, 0.12, 0.12, 261.0, 233.0, 0.50, 0.20, 147.0, 0.30, 0.20, 0.10, 5.0, None, "*_MM_*"),
    ("Demo Alanine (doublet)", 3.0, 0.12, 0.12, 260.0, 232.0, 0.40, 0.20, None, None, None, 0.10, 5.0, None, "*_MM_*"),
    ("Demo Succinate (QC fail)", 4.0, 0.12, 0.12, 289.0, 247.0, 0.55, 0.20, 172.0, 0.30, 0.20, 0.10, 5.0, None, "*_MM_*"),
)


@dataclass(frozen=True, slots=True)
class DemoDataset:
    directory: Path
    compound_list: Path


def _mode_headers(mode: AnalysisMode) -> tuple[str, ...]:
    return UNLABELLED_HEADERS if mode is AnalysisMode.UNLABELLED else LABELLED_HEADERS


def demo_compound_rows(analysis_mode: AnalysisMode | str) -> tuple[tuple, ...]:
    mode = AnalysisMode.coerce(analysis_mode)
    return _UNLABELLED_ROWS if mode is AnalysisMode.UNLABELLED else _LABELLED_ROWS


def export_compound_list_template(
    filepath: str | Path,
    analysis_mode: AnalysisMode | str = AnalysisMode.LABELLED,
) -> Path:
    """Write a starter compound-list template (.xlsx) for *analysis_mode*."""
    mode = AnalysisMode.coerce(analysis_mode)
    # "Demo Glycine (doublet)" becomes "Example Glycine".
    rows = tuple(
        ("Example " + row[0].removeprefix("Demo ").split(" (")[0], *row[1:])
        for row in demo_compound_rows(mode)
    )
    return write_compound_list_workbook(filepath, _mode_headers(mode), rows)


def demo_directory(analysis_mode: AnalysisMode | str) -> Path:
    mode = AnalysisMode.coerce(analysis_mode)
    return database.DB_FILE.parent / "demo" / mode.value


def _add_peak(
    traces: dict[int, np.ndarray],
    time_min: np.ndarray,
    mz: float,
    centre: float,
    amplitude: float,
    doublet: bool = False,
) -> None:
    """Add a Gaussian peak to the trace of nominal *mz*, with a neighbour peak for a doublet."""
    trace = traces.setdefault(int(mz), np.zeros_like(time_min))
    trace += amplitude * np.exp(-0.5 * ((time_min - centre) / _PEAK_SIGMA_MIN) ** 2)
    if doublet:
        _add_peak(traces, time_min, mz, centre + _NEIGHBOUR_OFFSET_MIN, amplitude * _NEIGHBOUR_SCALE)


def _labelled_traces(time_min: np.ndarray, sample: int, jitter: float) -> dict[int, np.ndarray]:
    corrector = NaturalAbundanceCorrector()
    traces: dict[int, np.ndarray] = {}
    standard, lactate, glycine, succinate = _LABELLED_ROWS

    def add(row: tuple, amplitudes: tuple, treated: tuple = (), doublet: bool = False) -> None:
        """*treated* holds the true isotopologue envelopes of the two treated samples."""
        _, tr, mass0, _, _, label_atoms, formula, _, tbdms, *_ = row
        measured = np.array([amplitudes[sample]])
        if label_atoms:
            # The MM and control samples are unlabelled, so all of the true signal is M+0.
            envelope = np.eye(label_atoms + 1)[0] if sample < 2 else np.array(treated[sample - 2])
            derivative, _ = corrector.calculate_derivative_formula(formula, tbdms=tbdms)
            matrix = corrector.build_correction_matrix(derivative, "C", label_atoms)
            measured = matrix @ (envelope * amplitudes[sample])
        for isotope, amplitude in enumerate(measured):
            _add_peak(traces, time_min, mass0 + isotope, tr + jitter, float(amplitude), doublet and isotope == 0)

    add(standard, (50000.0,) * 4)
    add(
        lactate,
        (40000.0, 32000.0, 38000.0, 35000.0),
        ([0.35, 0.02, 0.03, 0.60], [0.30, 0.02, 0.03, 0.65]),
    )
    add(
        glycine,
        (36000.0, 30000.0, 34000.0, 34000.0),
        ([0.45, 0.05, 0.50], [0.40, 0.05, 0.55]),
        doublet=True,
    )
    # Succinate drops below the 0.5% threshold in Demo_Treated_02.
    add(succinate, (34000.0, 28000.0, 31000.0, 80.0), ([0.40, 0.05, 0.35, 0.05, 0.15],) * 2)
    return traces


def _unlabelled_traces(time_min: np.ndarray, sample: int, jitter: float) -> dict[int, np.ndarray]:
    traces: dict[int, np.ndarray] = {}
    standard, lactate, alanine, succinate = _UNLABELLED_ROWS

    def add(row: tuple, amplitudes: tuple, doublet: bool = False, q1_ratio: float | None = None) -> None:
        """Qualifier peaks follow the row's expected ratios unless *q1_ratio* overrides the first."""
        _, tr, _, _, q_ion, q1_ion, q1_expected, _, q2_ion, q2_ratio, *_ = row
        ions = [(q_ion, 1.0), (q1_ion, q1_ratio or q1_expected)]
        if q2_ion is not None:
            ions.append((q2_ion, q2_ratio))
        for mz, ratio in ions:
            _add_peak(traces, time_min, mz, tr + jitter, amplitudes[sample] * ratio, doublet)

    add(standard, (50000.0,) * 4)
    add(lactate, (40000.0, 32000.0, 46000.0, 42000.0))
    add(alanine, (36000.0, 29000.0, 34000.0, 34000.0), doublet=True)
    # Succinate fails qualifier 1 in Demo_Treated_01 and drops below threshold in Demo_Treated_02.
    add(succinate, (34000.0, 28000.0, 31000.0, 60.0), q1_ratio=1.15 if sample == 2 else None)
    return traces


def _write_dense_cdf(
    path: Path,
    scan_time_s: np.ndarray,
    masses: np.ndarray,
    intensities: np.ndarray,
) -> None:
    """Write a dense scan x ion matrix to ANDI/AIA NetCDF."""
    from netCDF4 import Dataset

    n_scans, n_ions = intensities.shape
    with Dataset(path, "w", format="NETCDF3_CLASSIC") as cdf:
        cdf.createDimension("scan_number", n_scans)
        cdf.createDimension("point_number", n_scans * n_ions)
        cdf.createVariable("scan_acquisition_time", "f8", ("scan_number",))[:] = scan_time_s
        cdf.createVariable("mass_values", "f8", ("point_number",))[:] = np.tile(masses, n_scans)
        cdf.createVariable("intensity_values", "f8", ("point_number",))[:] = intensities.ravel()
        cdf.createVariable("scan_index", "i4", ("scan_number",))[:] = np.arange(n_scans) * n_ions
        cdf.createVariable("point_count", "i4", ("scan_number",))[:] = n_ions
        cdf.createVariable("total_intensity", "f8", ("scan_number",))[:] = intensities.sum(axis=1)


def generate_demo_dataset(analysis_mode: AnalysisMode | str) -> DemoDataset:
    """Create a fresh synthetic demo dataset (4 CDFs + compound list) for *analysis_mode*."""
    mode = AnalysisMode.coerce(analysis_mode)
    target = demo_directory(mode)
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)

    compound_list = target / f"demo_compounds_{mode.value}.xlsx"
    write_compound_list_workbook(compound_list, _mode_headers(mode), demo_compound_rows(mode))

    scan_time_s = np.arange(0.0, _RUN_MINUTES * 60.0 + _SCAN_STEP_S, _SCAN_STEP_S)
    rng = np.random.default_rng(_DEMO_SEED)
    build_traces = _unlabelled_traces if mode is AnalysisMode.UNLABELLED else _labelled_traces
    for sample, sample_name in enumerate(DEMO_SAMPLES):
        # The MM sample keeps exact retention times; the others drift a little.
        jitter = float(rng.uniform(-0.008, 0.008)) if sample else 0.0
        traces = build_traces(scan_time_s / 60.0, sample, jitter)
        mzs = sorted(traces)
        intensities = np.column_stack([traces[mz] for mz in mzs])
        intensities += _BASELINE_COUNTS + rng.normal(0.0, 3.0, size=intensities.shape)
        _write_dense_cdf(target / f"{sample_name}.cdf", scan_time_s, np.array(mzs) + _MASS_OFFSET_DA, intensities)

    return DemoDataset(directory=target, compound_list=compound_list)
