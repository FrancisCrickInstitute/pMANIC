import numpy as np
import pytest
from netCDF4 import Dataset

from manic.io.cdf_data_extractor import _read_spectrum
from manic.io.cdf_reader import read_cdf_file
from manic.processors.eic_calculator import EmptyRtWindowError, extract_eic


def _write_cdf(path, scan_minutes=None):
    if scan_minutes is None:
        scan_minutes = np.arange(6.0, 8.0, 0.05)
    points_per_scan = 3
    with Dataset(path, "w", format="NETCDF3_CLASSIC") as cdf:
        cdf.createDimension("scan_number", scan_minutes.size)
        cdf.createDimension("point_number", scan_minutes.size * points_per_scan)
        values = {
            "scan_acquisition_time": ("scan_number", scan_minutes * 60.0),
            "scan_index": ("scan_number", np.arange(scan_minutes.size) * points_per_scan),
            "point_count": ("scan_number", np.full(scan_minutes.size, points_per_scan)),
            "total_intensity": ("scan_number", np.arange(scan_minutes.size, dtype=float)),
            "mass_values": ("point_number", np.tile([174.0, 175.0, 176.0], scan_minutes.size)),
            "intensity_values": ("point_number", np.arange(scan_minutes.size * points_per_scan, dtype=float)),
        }
        for name, (dimension, data) in values.items():
            dtype = "i4" if name in ("scan_index", "point_count") else "f8"
            cdf.createVariable(name, dtype, (dimension,))[:] = data


@pytest.mark.parametrize("t_r", [7.0, 7.9, 6.0])
def test_window_read_extracts_the_same_eic_as_a_whole_file_read(tmp_path, t_r):
    path = tmp_path / "s1.cdf"
    _write_cdf(path)

    whole = extract_eic("Pyruvate", t_r, 174.0, read_cdf_file(path), 0.2, 0.2, 2)
    window = extract_eic(
        "Pyruvate",
        t_r,
        174.0,
        read_cdf_file(path, (t_r - 0.2, t_r + 0.2)),
        0.2,
        0.2,
        2,
    )

    assert window.time.tolist() == whole.time.tolist()
    assert window.intensity.tolist() == whole.intensity.tolist()
    assert read_cdf_file(path, (t_r - 0.2, t_r + 0.2)).scan_time.size < 40


def test_window_read_matches_a_whole_file_read_when_scan_times_are_out_of_order(
    tmp_path,
):
    path = tmp_path / "s1.cdf"
    _write_cdf(path, np.array([1.0, 2.0, 1.0, 3.0]))

    whole = extract_eic("Pyruvate", 1.0, 174.0, read_cdf_file(path), 0.2, 0.2, 2)
    window = extract_eic(
        "Pyruvate", 1.0, 174.0, read_cdf_file(path, (0.8, 1.2)), 0.2, 0.2, 2
    )

    assert window.intensity.tolist() == whole.intensity.tolist()


def test_whole_file_read_keeps_the_stored_scan_index_type(tmp_path):
    path = tmp_path / "s1.cdf"
    _write_cdf(path)

    assert read_cdf_file(path).scan_index.dtype == np.int32


def test_window_read_outside_the_run_has_no_scans(tmp_path):
    path = tmp_path / "s1.cdf"
    _write_cdf(path)

    with pytest.raises(EmptyRtWindowError):
        extract_eic("Pyruvate", 9.0, 174.0, read_cdf_file(path, (8.8, 9.2)), 0.2, 0.2, 2)


@pytest.mark.parametrize(
    "target, scan",
    [(1.0, 0), (1.125, 0), (1.2, 3), (2.0, 2), (2.95, 1), (3.1, 1), (0.9, 0), (2.5, None)],
)
def test_spectrum_comes_from_the_first_of_the_nearest_scans(tmp_path, target, scan):
    path = tmp_path / "s1.cdf"
    minutes = np.array([1.0, 3.0, 2.0, 1.25, 2.0])
    _write_cdf(path, minutes)

    mz, intensity, time = _read_spectrum(str(path), target, 0.15)

    if scan is None:
        assert mz.size == intensity.size == 0
    else:
        assert time == minutes[scan]
        # The first point of scan 0 has zero intensity and is dropped.
        expected = [(m, i) for m, i in zip((174, 175, 176), range(3 * scan, 3 * scan + 3)) if i]
        assert list(zip(mz, intensity)) == expected
