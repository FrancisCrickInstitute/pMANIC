"""M8: damaged, impossible and old inputs never give a silent wrong number.

An input that cannot be right must be refused with a reason the user can act on,
and nothing of it may be stored. An old input must give the numbers it always gave.
"""

from __future__ import annotations

import json
import shutil
import sqlite3

import numpy as np
import pytest
from conftest import MODES, import_demo, settle, table
from netCDF4 import Dataset
from openpyxl import load_workbook

from manic.io.compounds_import import import_compound_excel
from manic.io.data_exporter import DataExporter
from manic.io.demo_dataset import DEMO_INTERNAL_STANDARD, DEMO_SAMPLES, generate_demo_dataset
from manic.io.eic_importer import import_eics
from manic.io.legacy_rebuild import rebuild_export_from_files
from manic.models import database
from manic.models.session_export import import_session_overrides
from manic.ui.main_window import MainWindow

LABELLED, UNLABELLED = MODES


# ---- CDF files ---------------------------------------------------------------


def _set(name, change):
    def damage(path):
        with Dataset(path, "r+") as cdf:
            values = np.ma.getdata(cdf.variables[name][:]).copy()
            change(values)
            cdf.variables[name][:] = values

    return damage


def _without(name):
    def damage(path):
        source = path.with_suffix(".old")
        path.rename(source)
        with Dataset(source) as old, Dataset(path, "w", format="NETCDF3_CLASSIC") as new:
            for dim, size in old.dimensions.items():
                new.createDimension(dim, len(size))
            for key, var in old.variables.items():
                if key != name:
                    new.createVariable(key, var.dtype, var.dimensions)[:] = var[:]
        source.unlink()

    return damage


def _put(where, value):
    def change(values):
        values[where] = value

    return change


def _truncate(path):
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])


def _refusal(case, faults, call, *args):
    """The error that refused an input, or None. Any other exception is a crash, not a refusal."""
    try:
        call(*args)
    except (ValueError, OSError) as exc:
        return exc
    except Exception as exc:
        faults.append(f"{case}: unhandled {type(exc).__name__}: {exc}")
        return exc
    faults.append(f"{case}: accepted without a warning")
    return None


MID = slice(200, 400)
CDF_DAMAGE = {
    "empty file": lambda path: path.write_bytes(b""),
    "text file": lambda path: path.write_text("not a chromatogram\n"),
    "half a file": _truncate,
    "no intensity_values": _without("intensity_values"),
    "no scan_index": _without("scan_index"),
    "NaN intensities": _set("intensity_values", _put(slice(None, None, 7), np.nan)),
    "infinite intensities": _set("intensity_values", _put(slice(None, None, 7), np.inf)),
    "NaN masses": _set("mass_values", _put(slice(None, None, 7), np.nan)),
    "NaN scan times": _set("scan_acquisition_time", _put(MID, np.nan)),
    "scan times run backwards": _set("scan_acquisition_time", lambda v: _put(slice(None), v[::-1].copy())(v)),
    "scan_index past the data": _set("scan_index", _put(slice(200, None), 10**8)),
    "negative scan_index": _set("scan_index", _put(MID, -5)),
    "scan_index out of order": _set("scan_index", lambda v: _put(MID, v[MID][::-1].copy())(v)),
}


@pytest.mark.parametrize("damage", CDF_DAMAGE)
def test_damaged_cdf_is_refused(damage, faults):
    demo = generate_demo_dataset(LABELLED)
    import_compound_excel(demo.compound_list, LABELLED)
    name = DEMO_SAMPLES[2]
    CDF_DAMAGE[damage](demo.directory / f"{name}.cdf")
    refusal = _refusal(damage, faults, import_eics, demo.directory)
    if refusal and name not in str(refusal):
        faults.append(f"{damage}: the message does not name the file: {refusal}")
    if (name,) in table("SELECT sample_name FROM samples UNION SELECT sample_name FROM eic"):
        faults.append(f"{damage}: part of the file is in the database")


def test_same_sample_twice(faults):
    demo = generate_demo_dataset(LABELLED)
    import_compound_excel(demo.compound_list, LABELLED)
    first, second = (demo.directory / f"{name}.cdf" for name in DEMO_SAMPLES[:2])
    shutil.copyfile(second, first.with_suffix(".CDF"))
    refusal = _refusal("two files of one sample name", faults, import_eics, demo.directory)
    if refusal and first.stem not in str(refusal):
        faults.append(f"the message does not name the sample: {refusal}")
    if refusal and table("SELECT sample_name FROM samples UNION SELECT sample_name FROM eic"):
        faults.append("refused, but some samples were stored")


def test_import_failure_reaches_the_user(open_window, boxes, faults, uncaught):
    demo = generate_demo_dataset(LABELLED)
    CDF_DAMAGE["text file"](demo.directory / f"{DEMO_SAMPLES[0]}.cdf")
    window = open_window(LABELLED)
    window._load_compound_list_from(str(demo.compound_list), remember=False)
    window._load_cdf_folder(str(demo.directory), remember=False)
    settle(window)
    if "Import failed" not in boxes:
        faults.append(f"no message after a failed import: {boxes}")
    if window.cdf_data_loaded:
        faults.append("the window treats the failed import as loaded")


# ---- Compound lists ----------------------------------------------------------

NOT_NUMBERS = {"infinite": "inf", "text": "abc"}
BAD_LABELLED = {
    **{
        f"{column} {kind}": {column: value}
        for column in ("tR", "Mass0", "lOffset", "rOffset", "Amount in StdMix", "Int Std amount")
        for kind, value in NOT_NUMBERS.items()
    },
    **{f"{column} blank": {column: ""} for column in ("tR", "Mass0", "lOffset", "rOffset", "LabelAtoms")},
    **{f"{column} negative": {column: -0.2} for column in ("tR", "lOffset", "rOffset", "Mass0", "Int Std amount")},
    **{f"{column} negative": {column: -1} for column in ("LabelAtoms", "TBDMS", "MeOX", "Me")},
    **{f"{column} fractional": {column: 1.5} for column in ("LabelAtoms", "TBDMS", "MeOX", "Me")},
    **{f"{column} text": {column: "x"} for column in ("LabelAtoms", "TBDMS", "MeOX", "Me")},
    **{
        f"formula {formula or 'blank'}": {"Formula": formula}
        for formula in ("", "C3H6(OH)2", "c3h6o3", "C3H6O3?", "3C6H", "C-3H6", "Zz3H6O3", "H6O3", "C2H6O3", "C3.5H6O3")
    },
    "label type O": {"LabelType": "O"},
}
BAD_UNLABELLED = {
    **{
        f"{column} {kind}": {column: value}
        for column in ("tR", "lOffset", "rOffset", "QIon", "QualifierIon1", "Qualifier 1 Ratio",
                       "Qualifier 1 Tolerance", "tR Window", "Amount in StdMix", "Int Std amount")
        for kind, value in NOT_NUMBERS.items()
    },
    **{f"{column} blank": {column: ""} for column in ("tR", "lOffset", "rOffset", "QIon")},
    **{f"{column} negative": {column: -0.2} for column in ("tR", "lOffset", "rOffset", "QIon", "tR Window")},
    "same ion twice": {"QualifierIon1": 261.2},
}


def _write_list(path, mode, change, duplicate=False):
    """The demo list as CSV with ``change`` made to its lactate row."""
    demo = generate_demo_dataset(mode)
    header, *rows = [
        ["" if v is None else v for v in row]
        for row in load_workbook(demo.compound_list).active.iter_rows(values_only=True)
    ]
    for column, value in change.items():
        rows[1][header.index(column)] = value
    if duplicate:
        rows.append([rows[1][0], *rows[2][1:]])
    path.write_text("\n".join(",".join(map(str, row)) for row in [header, *rows]) + "\n")
    return demo


def _expect_refused(path, mode, case, faults):
    refusal = _refusal(case, faults, import_compound_excel, path, mode)
    if refusal and len(str(refusal)) < 10:
        faults.append(f"{case}: unhelpful message {str(refusal)!r}")
    if refusal and table("SELECT * FROM compounds"):
        faults.append(f"{case}: refused, but some compounds were stored")


@pytest.mark.parametrize("case", BAD_LABELLED)
def test_bad_labelled_list(case, tmp_path, faults):
    _write_list(tmp_path / "list.csv", LABELLED, BAD_LABELLED[case])
    _expect_refused(tmp_path / "list.csv", LABELLED, case, faults)


@pytest.mark.parametrize("case", BAD_UNLABELLED)
def test_bad_unlabelled_list(case, tmp_path, faults):
    _write_list(tmp_path / "list.csv", UNLABELLED, BAD_UNLABELLED[case])
    _expect_refused(tmp_path / "list.csv", UNLABELLED, case, faults)


@pytest.mark.parametrize("mode", MODES, ids=str)
def test_row_without_a_name_is_not_a_compound(mode, tmp_path, faults):
    _write_list(tmp_path / "list.csv", mode, {"name": ""})
    import_compound_excel(tmp_path / "list.csv", mode)
    names = {name for (name,) in table("SELECT compound_name FROM compounds")}
    if len(names) != 3 or not all(name.startswith("Demo ") for name in names):
        faults.append(f"a row without a name was stored: {sorted(names)}")


@pytest.mark.parametrize("mode", MODES, ids=str)
def test_unusable_list_files(mode, open_window, boxes, tmp_path, faults, uncaught):
    _write_list(tmp_path / "twice.csv", mode, {}, duplicate=True)
    _expect_refused(tmp_path / "twice.csv", mode, "one name on two rows", faults)
    (tmp_path / "empty.csv").write_text("")
    (tmp_path / "binary.xlsx").write_bytes(b"\x00\x01" * 50)
    header = (tmp_path / "twice.csv").read_text().splitlines()[0]
    (tmp_path / "header.csv").write_text(header + "\n")
    window = open_window(mode)
    for name in ("empty.csv", "binary.xlsx", "header.csv"):
        boxes.clear()
        window._load_compound_list_from(str(tmp_path / name), remember=False)
        if not boxes:
            faults.append(f"{name}: no message")
        if window.compound_data_loaded:
            faults.append(f"{name}: the window treats it as a loaded list")
            window.compound_data_loaded = False
            window._update_menu_states()


# ---- Internal standard -------------------------------------------------------


def _abundances(path) -> dict[tuple[str, str], object]:
    rows = list(load_workbook(path)["Abundances"].iter_rows(values_only=True))
    units = next(row for row in rows if row[0] == "Units")
    cells = {("Units", name): unit for name, unit in zip(rows[0][2:], units[2:])}
    for row in rows[rows.index(units) + 1:]:
        cells.update({(row[1], name): value for name, value in zip(rows[0][2:], row[2:])})
    return cells


@pytest.mark.parametrize("mode", MODES, ids=str)
@pytest.mark.parametrize("missing", ["signal", "amounts", "compound", "standard mix"])
def test_missing_internal_standard(mode, missing, tmp_path, faults):
    """Without a usable standard an amount is blank, refused or marked, never a plain number."""
    import_demo(mode)
    with database.get_connection() as conn:
        if missing == "signal":
            conn.execute("UPDATE compounds SET retention_time = 4.5, loffset = 0, roffset = 0 WHERE compound_name = ?", (DEMO_INTERNAL_STANDARD,))
        elif missing == "amounts":
            conn.execute("UPDATE compounds SET int_std_amount = NULL, amount_in_std_mix = NULL WHERE compound_name = ?", (DEMO_INTERNAL_STANDARD,))
        elif missing == "standard mix":
            conn.execute("UPDATE compounds SET mm_files = 'nothing_*'")
        else:
            conn.execute("UPDATE compounds SET deleted = 1 WHERE compound_name = ?", (DEMO_INTERNAL_STANDARD,))
    exporter = DataExporter(mode)
    exporter.set_internal_standard(DEMO_INTERNAL_STANDARD)
    try:
        exporter.export_to_excel(str(tmp_path / "out.xlsx"))
    except ValueError as exc:
        if DEMO_INTERNAL_STANDARD not in str(exc):
            faults.append(f"{missing}: the message does not name the standard: {exc}")
        return
    cells = _abundances(tmp_path / "out.xlsx")
    for (sample, compound), value in cells.items():
        if sample == "Units" or compound in (None, DEMO_INTERNAL_STANDARD) or value is None:
            continue
        if missing != "standard mix" or cells["Units", compound] == "nmol":
            faults.append(f"{missing}: {sample}/{compound} reads {value} {cells['Units', compound]}")


# ---- Files from MANIC 4.x ----------------------------------------------------


def _old_session(**extra) -> dict:
    compounds = [
        dict(zip(("compound_name", "retention_time", "loffset", "roffset", "mass0", "label_atoms", "deleted"), row))
        for row in table(
            "SELECT compound_name, retention_time, loffset, roffset, mass0, label_atoms, 0 FROM compounds"
        )
    ]
    return {
        "compounds": compounds,
        "session_overrides": [
            {"compound_name": "Demo Lactate", "sample_name": DEMO_SAMPLES[1],
             "retention_time": 2.01, "loffset": 0.08, "roffset": 0.09}
        ],
        "deleted_samples": [DEMO_SAMPLES[3]],
        "export_metadata": {"export_version": "4.1.0", "application": "MANIC"},
        **extra,
    }


def test_4x_session(tmp_path, faults):
    import_demo(LABELLED)
    settings = "SELECT compound_name, baseline_correction, deconvolution_level, int_std_amount, mm_files FROM compounds"
    before = table(settings)
    (tmp_path / "old.json").write_text(json.dumps(_old_session()))
    assert import_session_overrides(str(tmp_path / "old.json"), LABELLED) == (True, True)
    if table("SELECT compound_name, sample_name, retention_time, loffset, roffset FROM session_activity") != [
        ("Demo Lactate", DEMO_SAMPLES[1], 2.01, 0.08, 0.09)
    ]:
        faults.append("a 4.x peak window was not restored")
    if table("SELECT sample_name FROM samples WHERE deleted = 1") != [(DEMO_SAMPLES[3],)]:
        faults.append("a 4.x deleted sample was not restored")
    if table(settings) != before:
        faults.append("a 4.x session changed settings it does not hold")


def _override(**change):
    def damage(session):
        session["session_overrides"].append({**session["session_overrides"][0], "sample_name": DEMO_SAMPLES[2], **change})

    return damage


def _compound(**change):
    return lambda session: session["compounds"][-1].update(change)


BAD_SESSIONS = {
    "text tR": _override(retention_time="abc"),
    "NaN tR": _override(retention_time=float("nan")),
    "negative tR": _override(retention_time=-1.0),
    "negative offset": _override(loffset=-0.3),
    "missing offset": lambda s: (_override()(s), s["session_overrides"][-1].pop("roffset")),
    "text amount": _compound(int_std_amount="abc"),
    "negative amount": _compound(amount_in_std_mix=-2.0),
    "NaN amount": _compound(amount_in_std_mix=float("nan")),
    "ion at m/z 0": _compound(ions=[{"role": "quantifier", "ordinal": 0, "mz": 0}]),
    "overrides not a list": lambda s: s.update(session_overrides={"a": 1}),
}


@pytest.mark.parametrize("case", BAD_SESSIONS)
def test_damaged_session_changes_nothing(case, tmp_path, faults):
    import_demo(LABELLED)
    session = _old_session()
    BAD_SESSIONS[case](session)
    (tmp_path / "bad.json").write_text(json.dumps(session))
    tables = [f"SELECT * FROM {t}" for t in ("compounds", "samples", "session_activity", "compound_ions")]
    before = [table(sql) for sql in tables]
    ok, _ = import_session_overrides(str(tmp_path / "bad.json"), LABELLED)
    if ok:
        faults.append(f"{case}: imported")
    elif [table(sql) for sql in tables] != before:
        faults.append(f"{case}: refused, but part of it was applied")


SCHEMA_4X = """
CREATE TABLE compounds (id INTEGER PRIMARY KEY AUTOINCREMENT, compound_name TEXT NOT NULL UNIQUE,
    retention_time REAL, loffset REAL DEFAULT 0, roffset REAL DEFAULT 0, mass0 REAL,
    label_atoms INTEGER DEFAULT 0, formula TEXT, label_type TEXT DEFAULT 'C', tbdms INTEGER DEFAULT 0,
    meox INTEGER DEFAULT 0, me INTEGER DEFAULT 0, amount_in_std_mix REAL, int_std_amount REAL,
    mm_files TEXT, baseline_correction INTEGER DEFAULT 1, deleted INTEGER DEFAULT 0);
CREATE TABLE samples (id INTEGER PRIMARY KEY AUTOINCREMENT, sample_name TEXT NOT NULL UNIQUE,
    file_name TEXT, deleted INTEGER DEFAULT 0);
CREATE TABLE session_activity (id INTEGER PRIMARY KEY AUTOINCREMENT, compound_name TEXT NOT NULL,
    sample_name TEXT NOT NULL, retention_time REAL, loffset REAL, roffset REAL,
    sample_deleted INTEGER DEFAULT 0, UNIQUE(compound_name, sample_name));
INSERT INTO compounds (compound_name, retention_time, mass0, label_atoms, formula)
    VALUES ('Lactate', 2.0, 261, 3, 'C3H6O3');
INSERT INTO compounds (compound_name, retention_time, mass0, label_atoms, formula, baseline_correction)
    VALUES ('Alanine', 3.0, 260, 3, 'C3H7NO2', 0);
INSERT INTO samples (sample_name) VALUES ('s1');
INSERT INTO session_activity (compound_name, sample_name, retention_time, loffset, roffset)
    VALUES ('Lactate', 's1', 2.1, 0.1, 0.2);
"""


def test_4x_database_upgrade(tmp_path, monkeypatch, faults):
    old = tmp_path / "old.db"
    with sqlite3.connect(old) as conn:
        conn.executescript(SCHEMA_4X)
    conn.close()
    fresh = {t: {r[1] for r in table(f"PRAGMA table_info({t})")} for t in ("compounds", "samples", "session_activity")}
    monkeypatch.setattr(database, "DB_FILE", old)
    database.init_db()
    for name, columns in fresh.items():
        lacking = columns - {r[1] for r in table(f"PRAGMA table_info({name})")}
        if lacking:
            faults.append(f"upgraded {name} lacks {sorted(lacking)}")
    if table("SELECT retention_time, loffset, roffset FROM session_activity") != [(2.1, 0.1, 0.2)]:
        faults.append("the upgrade lost a peak window")
    if table("SELECT baseline_correction FROM compounds ORDER BY id") != [(1,), (0,)]:
        faults.append("the upgrade turned a compound's baseline correction back on")


def _exported(tmp_path):
    demo = import_demo(LABELLED)
    exporter = DataExporter(LABELLED)
    exporter.set_internal_standard(DEMO_INTERNAL_STANDARD)
    path = tmp_path / "original.xlsx"
    exporter.export_to_excel(str(path), include_carbon_enrichment=False)
    return demo, path


def test_external_rebuild_matches_the_export(tmp_path, faults):
    """Process External Data on a workbook and its own compound list gives that workbook back."""
    demo, original = _exported(tmp_path)
    rebuilt = tmp_path / "rebuilt.xlsx"
    try:
        rebuild_export_from_files(
            str(demo.compound_list), str(original), str(rebuilt), internal_standard=DEMO_INTERNAL_STANDARD
        )
    except ValueError as exc:
        faults.append(f"the app's own compound list was refused: {exc}")
        return
    before, after = load_workbook(original), load_workbook(rebuilt)
    if after.sheetnames != [name for name in before.sheetnames if name != "Notes"]:
        faults.append(f"sheets {before.sheetnames} became {after.sheetnames}")
        return
    for sheet in after.sheetnames:
        shapes = [(book[sheet].max_row, book[sheet].max_column) for book in (before, after)]
        if shapes[0] != shapes[1]:
            faults.append(f"{sheet} is {shapes[1]}, not {shapes[0]}")
            continue
        pairs = zip(before[sheet].iter_rows(values_only=True), after[sheet].iter_rows(values_only=True))
        for r, (a, b) in enumerate(pairs, 1):
            same = all(
                x == y or (isinstance(x, float) and isinstance(y, (int, float)) and np.isclose(x, y, rtol=1e-9))
                for x, y in zip(a, b)
            )
            if not same:
                faults.append(f"{sheet} row {r}: {a} became {b}")


def _cell(row, column, value):
    def change(sheet):
        sheet.cell(row, column).value = value

    return change


BAD_RAW_VALUES = {
    "text area": _cell(7, 4, "trace"),
    "blank area": _cell(7, 4, None),
    "isotope gap": _cell(3, 5, 5),
    "one sample twice": _cell(8, 2, DEMO_SAMPLES[0]),
    "unknown compound": lambda sheet: [sheet.cell(1, c, "Other") for c in range(4, 8)],
}


@pytest.mark.parametrize("case", BAD_RAW_VALUES)
def test_bad_raw_values_workbook(case, tmp_path, faults):
    demo, original = _exported(tmp_path)
    book = load_workbook(original)
    BAD_RAW_VALUES[case](book["Raw Values"])
    book.save(tmp_path / "bad.xlsx")
    compounds = tmp_path / "list.csv"
    header, *rows = load_workbook(demo.compound_list).active.iter_rows(values_only=True)
    lines = [[str(h).replace(" ", "") for h in header], *(["" if v is None else str(v) for v in r] for r in rows)]
    compounds.write_text("\n".join(map(",".join, lines)) + "\n")
    rebuild_export_from_files(str(compounds), str(original), str(tmp_path / "good.xlsx"))
    _refusal(case, faults, rebuild_export_from_files, str(compounds), str(tmp_path / "bad.xlsx"), str(tmp_path / "out.xlsx"))


def test_unknown_session_file_is_refused(open_window, boxes, files, tmp_path, faults, uncaught):
    import_demo(LABELLED)
    window: MainWindow = open_window(LABELLED)
    for name, text in {"empty": "", "text": "hello", "list": "[]", "no compounds": "{}",
                       "null compounds": '{"compounds": null}', "other mode": '{"compounds": [], "analysis_mode": "unlabelled"}',
                       "bad mode": '{"compounds": [], "analysis_mode": "x"}', "nested text": '{"compounds": ["a"]}'}.items():
        (tmp_path / "s.json").write_text(text)
        files["open"] = str(tmp_path / "s.json")
        boxes.clear()
        window.import_session()
        if boxes != ["Invalid Session File"]:
            faults.append(f"{name}: {boxes}")
