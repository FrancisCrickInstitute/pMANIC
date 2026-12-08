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

DEMO_SAMPLES = (
    "Demo_MM_01",
    "Demo_Control_01",
    "Demo_Treated_01",
    "Demo_Treated_02",
)

# Columns match LABELLED_HEADERS in compounds_export.py; masses are 2TBDMS [M-57]+ ions.
_LABELLED_ROWS: tuple[tuple, ...] = (
    ("Demo standard (Norvaline)", 1.0, 288.0, 0.12, 0.12, 0, "C5H11NO2", "C", 2, 0, 0, 1.0, 1.0, "*_MM_*"),
    ("Demo Lactate", 2.0, 261.0, 0.12, 0.12, 3, "C3H6O3", "C", 2, 0, 0, 5.0, None, "*_MM_*"),
    ("Demo Glycine (doublet)", 3.0, 246.0, 0.12, 0.12, 2, "C2H5NO2", "C", 2, 0, 0, 5.0, None, "*_MM_*"),
    ("Demo Succinate (low peak)", 4.0, 289.0, 0.12, 0.12, 4, "C4H6O4", "C", 2, 0, 0, 5.0, None, "*_MM_*"),
)

# Columns match UNLABELLED_HEADERS in compounds_export.py.
_UNLABELLED_ROWS: tuple[tuple, ...] = (
    ("Demo standard (Norvaline)", 1.0, 0.12, 0.12, 288.0, 186.0, 0.45, 0.20, 144.0, 0.25, 0.20, 0.10, 1.0, 1.0, "*_MM_*"),
    ("Demo Lactate", 2.0, 0.12, 0.12, 261.0, 233.0, 0.50, 0.20, 147.0, 0.30, 0.20, 0.10, 5.0, None, "*_MM_*"),
    ("Demo Alanine (doublet)", 3.0, 0.12, 0.12, 260.0, 232.0, 0.40, 0.20, None, None, None, 0.10, 5.0, None, "*_MM_*"),
    ("Demo Succinate (QC fail)", 4.0, 0.12, 0.12, 289.0, 247.0, 0.55, 0.20, 172.0, 0.30, 0.20, 0.10, 5.0, None, "*_MM_*"),
)

_TEMPLATE_LABELLED_NAMES = (
    "Example standard (Norvaline)",
    "Example Lactate",
    "Example Glycine",
    "Example Succinate",
)

_TEMPLATE_UNLABELLED_NAMES = (
    "Example standard (Norvaline)",
    "Example Lactate",
    "Example Alanine",
    "Example Succinate",
)


@dataclass(frozen=True, slots=True)
class DemoDataset:
    directory: Path
    compound_list: Path
    mode: AnalysisMode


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
    names = _TEMPLATE_UNLABELLED_NAMES if mode is AnalysisMode.UNLABELLED else _TEMPLATE_LABELLED_NAMES
    rows = tuple((name, *row[1:]) for name, row in zip(names, demo_compound_rows(mode)))
    return write_compound_list_workbook(filepath, _mode_headers(mode), rows)


def demo_directory(analysis_mode: AnalysisMode | str) -> Path:
    mode = AnalysisMode.coerce(analysis_mode)
    return database.DB_FILE.parent / "demo" / mode.value


def _gaussian(time_min: np.ndarray, centre: float, amplitude: float, sigma: float = _PEAK_SIGMA_MIN) -> np.ndarray:
    return amplitude * np.exp(-0.5 * ((time_min - centre) / sigma) ** 2)


def _write_dense_cdf(
    path: Path,
    scan_time_s: np.ndarray,
    masses: np.ndarray,
    intensities: np.ndarray,
) -> None:
    """Write a dense scan x ion matrix to ANDI/AIA NetCDF."""
    from netCDF4 import Dataset

    n_scans, n_ions = intensities.shape
    n_points = n_scans * n_ions
    mass_flat = np.tile(masses, n_scans)
    inten_flat = np.maximum(intensities, 0.0).reshape(n_points)
    scan_index = np.arange(n_scans, dtype=np.int32) * n_ions
    point_count = np.full(n_scans, n_ions, dtype=np.int32)
    total_intensity = np.maximum(intensities, 0.0).sum(axis=1)

    with Dataset(path, "w", format="NETCDF3_CLASSIC") as cdf:
        cdf.createDimension("scan_number", n_scans)
        cdf.createDimension("point_number", n_points)
        cdf.createVariable("scan_acquisition_time", "f8", ("scan_number",))[:] = scan_time_s
        cdf.createVariable("mass_values", "f8", ("point_number",))[:] = mass_flat
        cdf.createVariable("intensity_values", "f8", ("point_number",))[:] = inten_flat
        cdf.createVariable("scan_index", "i4", ("scan_number",))[:] = scan_index
        cdf.createVariable("point_count", "i4", ("scan_number",))[:] = point_count
        cdf.createVariable("total_intensity", "f8", ("scan_number",))[:] = total_intensity


def _labelled_signals(
    time_min: np.ndarray,
    sample_name: str,
    rng: np.random.Generator,
) -> tuple[np.ndarray, np.ndarray]:
    corrector = NaturalAbundanceCorrector()
    # Map nominal integer m/z -> scan intensity trace.
    traces: dict[int, np.ndarray] = {}

    def add_compound(
        mass0: int,
        tr: float,
        formula: str,
        label_atoms: int,
        tbdms: int,
        true_envelope: list[float],
        total_amp: float,
        neighbour_offset: float | None = None,
        neighbour_scale: float = 0.0,
    ) -> None:
        if label_atoms > 0:
            deriv, _ = corrector.calculate_derivative_formula(formula, tbdms=tbdms)
            matrix = corrector.build_correction_matrix(deriv, "C", label_atoms)
            measured = matrix @ (np.asarray(true_envelope, dtype=np.float64) * total_amp)
        else:
            measured = np.array([total_amp], dtype=np.float64)
        for idx, amp in enumerate(measured):
            mz = mass0 + idx
            trace = traces.setdefault(mz, np.zeros_like(time_min))
            trace += _gaussian(time_min, tr, float(amp))
            if neighbour_offset is not None and neighbour_scale > 0 and idx == 0:
                trace += _gaussian(time_min, tr + neighbour_offset, float(measured[idx]) * neighbour_scale)

    is_mm = sample_name == "Demo_MM_01"
    is_ctrl = sample_name == "Demo_Control_01"
    is_t1 = sample_name == "Demo_Treated_01"
    rt_jitter = 0.0 if is_mm else float(rng.uniform(-0.008, 0.008))

    # 1. Internal standard (Norvaline 2TBDMS [M-57]+ = 288)
    add_compound(288, 1.0 + rt_jitter, "C5H11NO2", 0, 2, [1.0], 50000.0)

    # 2. Clean labelled Lactate (M+3 enrichment in treated samples)
    lactate_env = (
        [1.0, 0.0, 0.0, 0.0]
        if (is_mm or is_ctrl)
        else ([0.35, 0.02, 0.03, 0.60] if is_t1 else [0.30, 0.02, 0.03, 0.65])
    )
    lactate_amp = 40000.0 if is_mm else (32000.0 if is_ctrl else (38000.0 if is_t1 else 35000.0))
    add_compound(261, 2.0 + rt_jitter, "C3H6O3", 3, 2, lactate_env, lactate_amp)

    # 3. Overlapping doublet Glycine (2TBDMS [M-57]+ = 246, neighbour at +0.085 min)
    glycine_env = (
        [1.0, 0.0, 0.0]
        if (is_mm or is_ctrl)
        else ([0.45, 0.05, 0.50] if is_t1 else [0.40, 0.05, 0.55])
    )
    glycine_amp = 36000.0 if is_mm else (30000.0 if is_ctrl else 34000.0)
    add_compound(
        246,
        3.0 + rt_jitter,
        "C2H5NO2",
        2,
        2,
        glycine_env,
        glycine_amp,
        neighbour_offset=0.085,
        neighbour_scale=0.65,
    )

    # 4. Succinate: strong in first three samples, below 0.5% threshold in Demo_Treated_02
    succ_env = (
        [1.0, 0.0, 0.0, 0.0, 0.0]
        if (is_mm or is_ctrl)
        else [0.40, 0.05, 0.35, 0.05, 0.15]
    )
    succ_amp = 34000.0 if is_mm else (28000.0 if is_ctrl else (31000.0 if is_t1 else 80.0))
    add_compound(289, 4.0 + rt_jitter, "C4H6O4", 4, 2, succ_env, succ_amp)

    sorted_mzs = sorted(traces)
    masses = np.asarray([mz + _MASS_OFFSET_DA for mz in sorted_mzs], dtype=np.float64)
    matrix = np.column_stack([traces[mz] for mz in sorted_mzs])
    matrix += _BASELINE_COUNTS + rng.normal(0.0, 3.0, size=matrix.shape)
    return masses, matrix


def _unlabelled_signals(
    time_min: np.ndarray,
    sample_name: str,
    rng: np.random.Generator,
) -> tuple[np.ndarray, np.ndarray]:
    traces: dict[int, np.ndarray] = {}

    def add_ions(
        tr: float,
        q_mz: int,
        q_amp: float,
        qualifiers: tuple[tuple[int, float], ...],
        neighbour_offset: float | None = None,
        neighbour_scale: float = 0.0,
    ) -> None:
        all_ions = ((q_mz, q_amp), *((mz, q_amp * ratio) for mz, ratio in qualifiers))
        for mz, amp in all_ions:
            trace = traces.setdefault(mz, np.zeros_like(time_min))
            trace += _gaussian(time_min, tr, amp)
            if neighbour_offset is not None and neighbour_scale > 0:
                trace += _gaussian(time_min, tr + neighbour_offset, amp * neighbour_scale)

    is_mm = sample_name == "Demo_MM_01"
    is_ctrl = sample_name == "Demo_Control_01"
    is_t1 = sample_name == "Demo_Treated_01"
    rt_jitter = 0.0 if is_mm else float(rng.uniform(-0.008, 0.008))

    # 1. Internal standard
    add_ions(1.0 + rt_jitter, 288, 50000.0, ((186, 0.45), (144, 0.25)))

    # 2. Clean Lactate
    lac_amp = 40000.0 if is_mm else (32000.0 if is_ctrl else (46000.0 if is_t1 else 42000.0))
    add_ions(2.0 + rt_jitter, 261, lac_amp, ((233, 0.50), (147, 0.30)))

    # 3. Overlapping doublet Alanine (neighbour peak at +0.085 min for deconvolution)
    ala_amp = 36000.0 if is_mm else (29000.0 if is_ctrl else 34000.0)
    add_ions(
        3.0 + rt_jitter,
        260,
        ala_amp,
        ((232, 0.40),),
        neighbour_offset=0.085,
        neighbour_scale=0.65,
    )

    # 4. Succinate: fails qualifier 1 in Demo_Treated_01, below threshold in Demo_Treated_02
    succ_amp = 34000.0 if is_mm else (28000.0 if is_ctrl else (31000.0 if is_t1 else 60.0))
    q1_ratio = 1.15 if is_t1 else 0.55
    add_ions(4.0 + rt_jitter, 289, succ_amp, ((247, q1_ratio), (172, 0.30)))

    sorted_mzs = sorted(traces)
    masses = np.asarray([mz + _MASS_OFFSET_DA for mz in sorted_mzs], dtype=np.float64)
    matrix = np.column_stack([traces[mz] for mz in sorted_mzs])
    matrix += _BASELINE_COUNTS + rng.normal(0.0, 3.0, size=matrix.shape)
    return masses, matrix


def generate_demo_dataset(
    analysis_mode: AnalysisMode | str,
    output_dir: str | Path | None = None,
) -> DemoDataset:
    """Create a fresh synthetic demo dataset (4 CDFs + compound list) for *analysis_mode*."""
    mode = AnalysisMode.coerce(analysis_mode)
    if output_dir is None:
        target = demo_directory(mode)
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True, exist_ok=True)
    else:
        target = Path(output_dir)
        target.mkdir(parents=True, exist_ok=True)

    compound_list = target / f"demo_compounds_{mode.value}.xlsx"
    write_compound_list_workbook(compound_list, _mode_headers(mode), demo_compound_rows(mode))

    n_scans = int(round((_RUN_MINUTES * 60.0) / _SCAN_STEP_S)) + 1
    scan_time_s = np.arange(n_scans, dtype=np.float64) * _SCAN_STEP_S
    time_min = scan_time_s / 60.0
    rng = np.random.default_rng(_DEMO_SEED)

    builder = _unlabelled_signals if mode is AnalysisMode.UNLABELLED else _labelled_signals
    for sample_name in DEMO_SAMPLES:
        masses, intensities = builder(time_min, sample_name, rng)
        _write_dense_cdf(target / f"{sample_name}.cdf", scan_time_s, masses, intensities)

    return DemoDataset(directory=target, compound_list=compound_list, mode=mode)
