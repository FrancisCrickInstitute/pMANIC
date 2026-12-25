from dataclasses import dataclass
from typing import Sequence

import numpy as np

from manic.io.cdf_reader import CdfFileData


class EmptyRtWindowError(ValueError):
    pass


@dataclass(slots=True)
class EIC:
    compound_name: str
    sample_name: str
    time: np.ndarray  # minutes
    intensity: np.ndarray
    label_atoms: int
    target_mzs: tuple[float, ...] = ()


def extract_eic(
    compound_name: str,
    t_r: float,
    target_mz: float,
    cdf: CdfFileData,
    mass_tol: float = 0.20,
    rt_window: float = 0.2,
    label_atoms: int = 0,
    target_mzs: Sequence[float] | None = None,
) -> EIC:
    """Return an EIC for `compound_name` or raise ValueError if empty."""

    times = cdf.scan_time / 60.0
    return _extract_eic_with_times(
        compound_name,
        t_r,
        target_mz,
        cdf,
        times,
        mass_tol,
        rt_window,
        label_atoms,
        target_mzs,
    )


def nominal_masses(mass, mass_tol: float) -> np.ndarray:
    """The whole m/z each point counts towards."""
    return np.floor((mass - mass_tol) + 0.5).astype(np.int32)


def _extract_eic_with_times(
    compound_name: str,
    t_r: float,
    target_mz: float,
    cdf: CdfFileData,
    times: np.ndarray,
    mass_tol: float,
    rt_window: float,
    label_atoms: int = 0,
    target_mzs: Sequence[float] | None = None,
    file_nominal: np.ndarray | None = None,
) -> EIC:
    """Shared extraction kernel for one compound, or many from the same file.

    ``file_nominal`` holds ``nominal_masses`` of the whole file, so that many
    compounds share them.
    """

    label_atoms = int(label_atoms) if label_atoms else 0
    times = np.asarray(times, dtype=np.float64)
    if times.shape != cdf.scan_time.shape:
        raise ValueError("times must contain one value per CDF scan")

    time_mask = (times >= t_r - rt_window) & (times <= t_r + rt_window)
    idx = np.where(time_mask)[0]
    if idx.size == 0:
        raise EmptyRtWindowError("no scans inside RT window")

    starts = cdf.scan_index[idx]
    if idx[-1] + 1 < len(cdf.scan_index):
        ends = cdf.scan_index[idx + 1]
    else:
        ends = np.append(cdf.scan_index[idx[1:]], len(cdf.mass))

    if np.any(np.asarray(ends) < np.asarray(starts)):
        raise ValueError("scan_index must not decrease")

    # A masked scan index cannot bound a slice, so it keeps the per-scan path too.
    plain = not any(
        np.ma.isMaskedArray(values) for values in (cdf.mass, cdf.intensity, starts, ends)
    )
    if plain and np.array_equal(starts[1:], ends[:-1]):
        # Consecutive scans are one contiguous run of points: slice it once.
        # Masked arrays keep the per-scan path, which concatenates them unmasked.
        window = slice(starts[0], ends[-1])
        intensity = cdf.intensity[window]
        nominal = (
            nominal_masses(cdf.mass[window], mass_tol)
            if file_nominal is None
            else file_nominal[window]
        )
        scan_ends = ends - starts[0]
    else:
        scans = np.array([starts, ends]).T
        nominal = nominal_masses(np.concatenate([cdf.mass[s:e] for s, e in scans]), mass_tol)
        intensity = np.concatenate([cdf.intensity[s:e] for s, e in scans])
        scan_ends = np.cumsum(scans[:, 1] - scans[:, 0])

    num_scans = len(idx)
    if target_mzs is None:
        target_mzs_array = target_mz + np.arange(label_atoms + 1, dtype=np.float64)
    else:
        target_mzs_array = np.asarray(tuple(target_mzs), dtype=np.float64)
        if target_mzs_array.ndim != 1 or target_mzs_array.size == 0:
            raise ValueError("target_mzs must contain at least one m/z value")

    num_channels = int(target_mzs_array.size)
    intensities_arr = np.zeros((num_channels, num_scans), dtype=np.float64)
    targets = np.floor(target_mzs_array + 0.5).astype(np.int32)

    # Only the points between the lowest and highest channel can count.
    points = np.flatnonzero((nominal >= targets.min()) & (nominal <= targets.max()))
    nominal = nominal[points]
    intensity = intensity[points]
    scan_of = np.searchsorted(scan_ends, points, side="right")
    for channel_index, target in enumerate(targets):
        hits = nominal == target
        intensities_arr[channel_index] = np.bincount(
            scan_of[hits], intensity[hits], minlength=num_scans
        )

    return EIC(
        compound_name,
        cdf.sample_name,
        times[time_mask],
        intensities_arr.ravel(),
        label_atoms,
        tuple(float(mz) for mz in target_mzs_array),
    )
