import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np


@dataclass(slots=True)
class CdfFileData:
    sample_name: str  # stem, e.g. "sample_01"
    file_path: str  # full path as str
    scan_time: np.ndarray
    mass: np.ndarray
    intensity: np.ndarray
    scan_index: np.ndarray
    point_count: np.ndarray
    total_intensity: np.ndarray


def _plain(values) -> np.ndarray:
    # netCDF4 returns masked arrays, and slicing one per scan is slow; keep the
    # mask only where a fill value actually hides data.
    if np.ma.is_masked(values):
        return values
    data = np.ma.getdata(values)
    # Masked-array arithmetic promotes float32 to float64, so plain data must
    # too, or float32 files would round differently.
    return data.astype(np.float64, copy=False) if data.dtype.kind == "f" else data


def read_cdf_file(
    path: str | Path, rt_range: tuple[float, float] | None = None
) -> CdfFileData:
    """Read a CDF file, or only the scans inside ``rt_range`` (minutes).

    Raises ValueError, with the file name, when the file cannot be read or its
    contents cannot be a chromatogram.
    """
    # Defer netCDF4/HDF5 shared-library load until a CDF file is actually opened.
    from netCDF4 import Dataset

    path = Path(path).expanduser()
    try:
        with Dataset(path, "r") as cdf:
            return _read(cdf, path, rt_range)
    except KeyError as exc:
        raise ValueError(f"{path.name} has no variable {exc}") from exc
    except (OSError, RuntimeError, ValueError, IndexError) as exc:
        raise ValueError(f"{path.name} cannot be read: {exc}") from exc


def _read(cdf, path: Path, rt_range: tuple[float, float] | None) -> CdfFileData:
    variables = cdf.variables
    scan_time = variables["scan_acquisition_time"][:]
    scan_index = variables["scan_index"][:]
    _check_scans(cdf, path, scan_time, scan_index)
    if rt_range is None:
        scans = points = slice(None)
    else:
        scans, points = _window_slices(scan_time, scan_index, rt_range)
    index = scan_index[scans]
    if points.start:
        index = index - index.dtype.type(points.start)
    mass = _plain(variables["mass_values"][points])
    intensity = _plain(variables["intensity_values"][points])
    for name, values in (("masses", mass), ("intensities", intensity)):
        # A sum is finite only when every value is, and needs no array of flags.
        # Points masked as missing are left out, and a scan range may hold no others.
        total = values.sum(dtype=np.float64)
        if total is not np.ma.masked and not math.isfinite(total):
            raise ValueError(f"some {name} are not numbers")
    return CdfFileData(
        sample_name=path.stem,
        file_path=str(path),
        scan_time=_plain(scan_time[scans]),
        mass=mass,
        intensity=intensity,
        scan_index=_plain(index),
        point_count=_plain(variables["point_count"][scans]),
        total_intensity=_plain(variables["total_intensity"][scans]),
    )


def _check_scans(cdf, path: Path, scan_time, scan_index) -> None:
    # netCDF-3 has no compression, and the library reads the missing end of a cut file as zeros.
    # shortcut: a cut shorter than the header passes, check offsets if one is ever seen
    if cdf.data_model.startswith("NETCDF3"):
        needed = sum(v.size * v.dtype.itemsize for v in cdf.variables.values())
        if path.stat().st_size < needed:
            raise ValueError("the file is incomplete")
    times, starts = np.ma.getdata(scan_time), np.ma.getdata(scan_index)
    if not np.isfinite(times).all():
        raise ValueError("some scan times are not numbers")
    points = cdf.variables["mass_values"].size
    if cdf.variables["intensity_values"].size != points:
        raise ValueError("there is not one intensity for each mass")
    if starts.size < times.size or starts.size and (
        starts[0] < 0 or starts[-1] > points or (starts[1:] < starts[:-1]).any()
    ):
        raise ValueError("scan_index does not match the mass data")


def _window_slices(scan_time, scan_index, rt_range: tuple[float, float]):
    minutes = np.asarray(scan_time / 60.0, dtype=np.float64)
    inside = np.flatnonzero((minutes >= rt_range[0]) & (minutes <= rt_range[1]))
    if inside.size == 0:
        return slice(0, 0), slice(0, 0)
    starts = np.asarray(scan_index)
    # Keep one scan past the window so extract_eic ends every scan where a whole-file read does.
    end = min(int(inside[-1]) + 2, starts.size)
    end_point = int(starts[end]) if end < starts.size else None
    return slice(int(inside[0]), end), slice(int(starts[inside[0]]), end_point)
