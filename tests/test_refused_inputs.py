"""Input that cannot be right is refused with a reason, and none of it is stored."""

import numpy as np
import pytest
from netCDF4 import Dataset

from manic.io.cdf_reader import read_cdf_file
from manic.io.compounds_import import import_compound_excel
from manic.io.demo_dataset import generate_demo_dataset
from manic.io.eic_importer import import_eics
from manic.models.analysis import AnalysisMode


def _damage(path, name, value):
    with Dataset(path, "r+") as cdf:
        values = cdf.variables[name][:]
        values[5] = value
        cdf.variables[name][:] = values


@pytest.mark.parametrize(
    "name, value",
    [("intensity_values", np.nan), ("mass_values", np.inf), ("scan_acquisition_time", np.nan), ("scan_index", -5)],
)
def test_damaged_cdf_names_the_file(name, value):
    demo = generate_demo_dataset(AnalysisMode.LABELLED)
    path = next(demo.directory.glob("*.cdf"))
    _damage(path, name, value)
    with pytest.raises(ValueError, match=path.name):
        read_cdf_file(path)


def test_cut_cdf_is_refused():
    demo = generate_demo_dataset(AnalysisMode.LABELLED)
    path = next(demo.directory.glob("*.cdf"))
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])
    with pytest.raises(ValueError, match="incomplete"):
        read_cdf_file(path)


def test_two_files_of_one_sample_are_refused():
    demo = generate_demo_dataset(AnalysisMode.LABELLED)
    import_compound_excel(demo.compound_list)
    path = next(demo.directory.glob("*.cdf"))
    path.with_suffix(".Cdf").write_bytes(path.read_bytes())
    with pytest.raises(ValueError, match=path.stem):
        import_eics(demo.directory)
