"""Input that cannot be right is refused with a reason, and none of it is stored."""

import json

import numpy as np
import pandas as pd
import pytest
from netCDF4 import Dataset

from manic.io.cdf_reader import read_cdf_file
from manic.io.compounds_import import import_compound_excel, taken_compound_names
from manic.io.demo_dataset import generate_demo_dataset
from manic.io.eic_importer import import_eics
from manic.io.legacy_rebuild import rebuild_export_from_files
from manic.models.analysis import AnalysisMode
from manic.models.session_export import import_session_overrides, validate_method_file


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


def test_cdf_range_with_only_missing_points_is_read():
    demo = generate_demo_dataset(AnalysisMode.LABELLED)
    path = next(demo.directory.glob("*.cdf"))
    with Dataset(path, "r+") as cdf:
        cdf.variables["intensity_values"][:] = np.ma.masked_all(cdf.variables["intensity_values"].size)
    assert np.ma.getmaskarray(read_cdf_file(path).intensity).all()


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
    if path.with_suffix(".Cdf").exists():
        pytest.skip("this file system ignores case, so it cannot hold both files")
    path.with_suffix(".Cdf").write_bytes(path.read_bytes())
    with pytest.raises(ValueError, match=path.stem):
        import_eics(demo.directory)


HEADERS = {
    "labelled": "name,tR,Mass0,lOffset,rOffset,LabelAtoms,Formula,LabelType,TBDMS,MeOX,Me,"
    "Amount in StdMix,Int Std amount,MM Files\n",
    "unlabelled": "name,tR,lOffset,rOffset,QIon,QualifierIon1\n",
}


@pytest.mark.parametrize(
    "mode, rows, reason",
    [
        ("labelled", "A,inf,100,0.1,0.1,0,,C,0,0,0,,,\n", "retention_time"),
        ("labelled", "A,1,100,-0.1,0.1,0,,C,0,0,0,,,\n", "loffset"),
        ("labelled", "A,1,100,0.1,0.1,0,,C,1.5,0,0,,,\n", "tbdms"),
        ("labelled", "A,1,100,0.1,0.1,0,,C,0,0,0,,,\n" * 2, "more than once"),
        ("labelled", "A,1,100,0.1,0.1,0,,C,0,0,0,abc,,\n", r"row 2 \(A\): amountinstdmix"),
        ("labelled", "", "no compounds"),
        ("unlabelled", "A,1,,0.1,100,101\n", "loffset"),
        ("unlabelled", "A,1,0.1,0.1,100,inf\n", "qualifierion1"),
        ("unlabelled", "A,1,0.1,0.1,100,101\n" * 2, "more than once"),
    ],
)
def test_bad_compound_list(tmp_path, mode, rows, reason):
    path = tmp_path / "list.csv"
    path.write_text(HEADERS[mode] + rows)
    with pytest.raises(ValueError, match=reason):
        import_compound_excel(path, mode)
    assert taken_compound_names() == set()


def test_cells_holding_only_spaces_are_empty(tmp_path):
    path = tmp_path / "list.csv"
    path.write_text(HEADERS["labelled"] + "101,1,100,0.1,0.1,0, , , , , , , , \n")
    assert import_compound_excel(path) == 1
    assert taken_compound_names() == {"101"}


def test_unlabelled_row_without_a_name_is_skipped(tmp_path):
    path = tmp_path / "list.csv"
    path.write_text(HEADERS["unlabelled"] + "A,1,0.1,0.1,100,101\n,2,0.1,0.1,200,201\n")
    assert import_compound_excel(path, "unlabelled") == 1
    assert taken_compound_names() == {"A"}


@pytest.mark.parametrize("change", [{"retention_time": -1.0}, {"loffset": "abc"}, {"roffset": float("nan")}])
def test_session_with_an_impossible_window_is_refused(tmp_path, change):
    window = {"compound_name": "A", "sample_name": "s", "retention_time": 1.0, "loffset": 0.1, "roffset": 0.1}
    path = tmp_path / "session.json"
    path.write_text(json.dumps({"compounds": [], "session_overrides": [{**window, **change}]}))
    assert import_session_overrides(str(path)) == (False, False)
    assert next(iter(change)) in validate_method_file(str(path))[1]
    window["loffset"] = None  # An old file's empty value means the compound's own.
    path.write_text(json.dumps({"compounds": [], "session_overrides": [window]}))
    assert import_session_overrides(str(path))[0]


@pytest.mark.parametrize("samples, compound, reason", [(["s", "s"], "A", "more than once"), (["s"], "B", "A")])
def test_external_data_must_match_its_list(tmp_path, samples, compound, reason):
    rows = [["Compound Name", None, compound], ["Mass", None, 100], ["Isotope", None, 0], ["tR", None, 1.0]]
    rows += [[None, sample, 5.0] for sample in samples]
    pd.DataFrame(rows).to_excel(tmp_path / "raw.xlsx", sheet_name="Raw Values", header=False, index=False)
    (tmp_path / "list.csv").write_text("name,tR,Mass0,lOffset,rOffset,LabelAtoms\nA,1,100,0.1,0.1,0\n")
    with pytest.raises(ValueError, match=reason):
        rebuild_export_from_files(
            str(tmp_path / "list.csv"), str(tmp_path / "raw.xlsx"), str(tmp_path / "out.xlsx")
        )
