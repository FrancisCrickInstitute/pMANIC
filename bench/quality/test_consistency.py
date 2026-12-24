"""M7: the grid, the charts, the workbook and a replayed session must agree.

Seeded random edits go through the same slots and buttons a user reaches. After
each one the shown compound is compared with a workbook the app exports then, and
at the end the session is replayed on freshly imported raw data.
"""

from __future__ import annotations

import math
import random
import statistics

import pytest
from conftest import MODES, load_demo, settle, table
from openpyxl import load_workbook
from PySide6.QtWidgets import QDialog

from manic.io.compound_reader import read_compound_with_session
from manic.io.demo_dataset import DEMO_INTERNAL_STANDARD
from manic.models import database
from manic.models.analysis import AnalysisMode
from manic.ui.export_options_dialog import ExportOptionsDialog
from manic.validation.peak_verdict import PEAK_VERDICT_FILL, PeakReview
from manic.validation.unlabelled_identity import qualifier_outcome

SEEDS = range(4)
STEPS = 30
# The edits that change areas are the ones worth repeating.
OFTEN = ["move_window"] * 6 + ["navigate", "review", "reset_window", "sample_fit", "note"] * 2
EXPECTED_BOXES = (
    "Exported ", "Imported ", "Regenerated ", "Reset Peak Window", "Import Session Overrides",
    "No Internal Standard Selected",
)
USER_TABLES = {
    "peak reviews": "SELECT * FROM peak_review ORDER BY 1, 2",
    "notes": "SELECT * FROM sample_note ORDER BY 1, 2",
    "sample fit types": "SELECT * FROM sample_fit_type ORDER BY 1, 2",
    "peak windows": "SELECT compound_name, sample_name, retention_time, loffset, roffset"
    " FROM session_activity ORDER BY 1, 2",
    "deleted samples": "SELECT sample_name FROM samples WHERE deleted = 1 ORDER BY 1",
    "compound settings": "SELECT compound_name, deleted, baseline_correction, deconvolution_level,"
    " deconvolution_fit_type, deconvolution_noise_gate FROM compounds ORDER BY 1",
}


@pytest.fixture(autouse=True)
def accept_dialogs(monkeypatch):
    monkeypatch.setattr(ExportOptionsDialog, "exec", lambda self: QDialog.Accepted)


def load_window(open_window, mode):
    window = open_window(mode)
    load_demo(window)
    return window


def export(window, files, path) -> dict[str, list[list[tuple]]]:
    """The workbook File > Export writes now, as {sheet: rows of (value, fill)}."""
    files["save"] = str(path)
    path.unlink(missing_ok=True)
    window.export_data()
    settle(window)
    book = load_workbook(path)
    return {
        sheet.title: [
            [(c.value, "#" + c.fill.fgColor.rgb[2:] if c.fill.fill_type else None) for c in row]
            for row in sheet.iter_rows()
        ]
        for sheet in book
    }


def by_cell(rows) -> dict[tuple[str, str], list[tuple]]:
    """{(sample, compound): its cells} for a sheet with compounds across and samples down."""
    cells: dict[tuple[str, str], list[tuple]] = {}
    header = [cell[0] for cell in rows[0]]
    for row in rows[1:]:
        if row[1][0] is None:
            continue
        for name, cell in zip(header[2:], row[2:]):
            if name:
                cells.setdefault((row[1][0], name), []).append(cell)
    return cells


def close(a, b) -> bool:
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)


def compare_views(window, book, found) -> None:
    """Everything on screen for the shown compound against the workbook."""
    compound = window.graph_view.get_current_compound()
    raw = by_cell(book["Raw Values"])
    exported = {sample for sample, _ in raw}
    listed = window.toolbar.get_selected_samples()
    plots = window.graph_view._current_plots
    shown = [plot.sample_name for plot in plots]
    if not set(listed) <= exported or sorted(shown) != sorted(listed):
        found.append(f"samples: grid {shown}, list {listed}, workbook {sorted(exported)}")
        return
    if set(window.toolbar.compound_list.real_names()) != {name for _, name in raw}:
        found.append("compound list differs from the workbook's columns")
    if (shown and compound != window.toolbar.get_selected_compound()) or not shown:
        found.append(f"grid shows {compound!r}, list selects {window.toolbar.get_selected_compound()!r}")
        return

    centres = []
    for plot in plots:
        where = f"{compound}/{plot.sample_name}"
        verdict = plot.parent().verdict
        fills = {fill for _, fill in raw[plot.sample_name, compound]}
        if fills != {PEAK_VERDICT_FILL[verdict]}:
            found.append(f"{where}: tile verdict {verdict}, workbook fill {fills}")
        stored = read_compound_with_session(compound, plot.sample_name)
        guides = sorted(
            series.at(0).x()
            for series in plot.chart().series()
            if series.isVisible() and series.property("guide_role") in ("rt", "window")
        )
        rt = stored.retention_time
        expected = sorted((rt - stored.loffset, rt, rt + stored.roffset))
        if len(guides) != 3 or not all(map(close, guides, expected)):
            found.append(f"{where}: guide lines {guides}, stored window {expected}")
        elif guides:
            centres.append(guides[1])
    headers = {row[0][0]: row for row in book["Raw Values"][:5]}
    column = [cell[0] for cell in book["Raw Values"][0]].index(compound)
    if set(shown) == exported and centres:
        median = headers["tR (median)"][column][0]
        if not close(median, statistics.median(centres)):
            found.append(f"{compound}: workbook tR {median}, tiles {centres}")

    labelled = window.analysis_mode is AnalysisMode.LABELLED
    preview = labelled and window.preview_nat_abundance
    areas = by_cell(book["Corrected Values"]) if preview else raw
    ratios = window.summary.isotopologue_ratios
    abundance = window.summary.total_abundance
    charted = abundance._current_sample_names or []
    if sorted(charted) != sorted(shown):
        found.append(f"{compound}: abundance chart has {charted}, grid has {shown}")
        return
    for row, sample in enumerate(charted):
        values = [value or 0.0 for value, _ in areas[sample, compound]]
        total = sum(values)
        if not close(abundance._current_abundances[row], total):
            found.append(
                f"{compound}/{sample}: charted area {abundance._current_abundances[row]}, workbook {total}"
            )
        if labelled and len(values) > 1 and total > 0:
            if ratios._current_ratios is None or list(ratios._current_sample_names) != list(charted):
                found.append(f"{compound}: no ratios for the samples shown")
                return
            shares = [value / total for value in values]
            shown_shares = list(ratios._current_ratios[row])
            if len(shown_shares) != len(shares) or not all(map(close, shown_shares, shares)):
                found.append(f"{compound}/{sample}: ratios {ratios._current_ratios[row]}, workbook {shares}")
    if not labelled:
        compare_identity(window, book, compound, found)
    notes = {(r[0][0], r[1][0]): r[2][0] for r in book["Notes"][1:]}
    for plot in plots:
        if window.graph_view.note_for(plot) != notes.get((compound, plot.sample_name), ""):
            found.append(f"{compound}/{plot.sample_name}: tile note differs from the workbook")


def compare_identity(window, book, compound, found) -> None:
    rows = book["Qualifier QC"]
    columns = [
        i for i, (name, value) in enumerate(zip(rows[0], rows[4]))
        if name[0] == compound and value[0] == "Outcome"
    ]
    outcomes = {row[1][0]: row[columns[0]][0] for row in rows[5:]}
    identity = window.summary.targeted_qc._identity
    charted = {s.sample_name: qualifier_outcome(s.qc).value for s in identity.samples} if identity else {}
    for sample, outcome in charted.items():
        if outcomes[sample] != outcome:
            found.append(f"{compound}/{sample}: identity chart {outcome}, workbook {outcomes[sample]}")
    if set(charted) != set(window.graph_view.get_current_samples()):
        found.append(f"{compound}: identity chart shows {sorted(charted)}")


class Edits:
    """The random edits. Each method is one thing a user does."""

    def __init__(self, window, rng):
        self.window = window
        self.rng = rng

    def _some_plots(self):
        plots = self.window.graph_view._current_plots
        return self.rng.sample(plots, self.rng.randint(1, len(plots)))

    def _select(self):
        """Select some tiles, or none, which targets every shown sample."""
        names = [p.sample_name for p in self._some_plots()] if self.rng.random() < 0.7 else []
        self.window.graph_view.select_samples(names)

    def navigate(self):
        names = self.window.toolbar.compound_list.real_names()
        self.window.toolbar.compound_list.setCurrentRow(self.rng.randrange(len(names)))

    def move_window(self):
        self._select()
        form = self.window.toolbar.integration
        compound = read_compound_with_session(
            self.window.graph_view.get_current_compound(),
            self.window.graph_view.get_current_samples()[0],
        )
        fields = {
            "tr_input": compound.retention_time + self.rng.choice([-0.04, 0.03, 0.06, 0.25]),
            "lo_input": self.rng.uniform(0.04, 0.3),
            "ro_input": self.rng.uniform(0.04, 0.3),
        }
        for name in self.rng.sample(sorted(fields), self.rng.randint(1, 3)):
            form.findChild(type(form.tr_window_edit), name).setText(f"{fields[name]:.4f}")
        form.apply_button.click()

    def reset_window(self):
        self._select()
        self.window.toolbar.integration.restore_button.click()

    def widen_extract(self):
        form = self.window.toolbar.integration
        form.tr_window_edit.setText(f"{self.rng.uniform(0.2, 0.5):.3f}")
        form.regenerate_button.click()

    def review(self):
        self._select()
        view = self.window.graph_view
        view.toggle_peak_review(self.rng.choice(view._current_plots), self.rng.choice(list(PeakReview)))

    def sample_fit(self):
        self._select()
        view = self.window.graph_view
        fit = self.rng.choice([None, "auto", "gaussian", "bi_gaussian", "emg"])
        view._emit_sample_fit_type(self.rng.choice(view._current_plots), fit)

    def note(self):
        plot = self.rng.choice(self.window.graph_view._current_plots)
        self.window.graph_view.set_note(plot, self.rng.choice(["", "check this", "=1+1 not a formula"]))

    def deconvolution(self):
        self.window.apply_deconvolution(
            self.window.selected_compound_name(),
            self.rng.choice(["off", "2", "4", "7"]),
            self.rng.choice(["auto", "gaussian", "emg"]),
            self.rng.choice(["off", "balanced", "aggressive"]),
            apply_to_all=False,
        )

    def baseline(self):
        self.window.toolbar.baseline_checkbox.click()

    def threshold(self):
        self.window.apply_min_peak_area_ratio(self.rng.choice([0.0, 0.005, 0.05, 0.05, 0.3]))

    def legacy_integration(self):
        self.window.apply_use_legacy_integration(not self.window.use_legacy_integration)

    def preview(self):
        self.window.apply_nat_abundance_preview(not self.window.preview_nat_abundance)

    def mass_tolerance(self):
        self.window.apply_mass_tolerance(self.rng.choice([0.1, 0.2, 0.3]))

    def standard(self):
        toolbar = self.window.toolbar
        if DEMO_INTERNAL_STANDARD in toolbar.compound_list.real_names() and self.rng.random() < 0.8:
            toolbar.standard.set_internal_standard(DEMO_INTERNAL_STANDARD)
            toolbar.on_internal_standard_selected(DEMO_INTERNAL_STANDARD)
        else:
            toolbar.on_internal_standard_cleared()

    def reference_isotope(self):
        self.window.apply_internal_standard_reference_isotope(
            self.rng.randint(0, self.window.internal_standard_label_atoms())
        )

    def show_some(self):
        self.window.focus_on_samples([p.sample_name for p in self._some_plots()])

    def show_all(self):
        self.window.show_all_samples()

    def delete_sample(self):
        names = self.window.toolbar.get_selected_samples()
        if len(names) > 2:
            gone = [self.rng.choice(names)]
            database.soft_delete_samples(gone)
            self.window.toolbar.samples_deleted.emit(gone)

    def restore_samples(self):
        gone = database.get_deleted_samples()
        if gone:
            database.restore_samples(gone)
            self.window.toolbar.samples_restored.emit(gone)

    def delete_compound(self):
        names = self.window.toolbar.compound_list.real_names()
        if len(names) > 2:
            gone = self.rng.choice(names)
            database.soft_delete_compound(gone)
            self.window.toolbar.compounds_deleted.emit([gone])

    def restore_compounds(self):
        gone = database.get_deleted_compounds()
        if gone:
            database.restore_compounds(gone)
            self.window.toolbar.compounds_restored.emit(gone)


def edits_for(mode) -> list[str]:
    names = [n for n in vars(Edits) if not n.startswith("_")]
    labelled_only = {"preview", "reference_isotope"}
    return [n for n in names if mode is AnalysisMode.LABELLED or n not in labelled_only]


def random_edits(window, rng, count, after=lambda name: None) -> None:
    edits = Edits(window, rng)
    # A review needs a verdict to act on, so start with a standard chosen.
    names = ["standard", *rng.choices(edits_for(window.analysis_mode) + OFTEN, k=count - 1)]
    for name in names:
        getattr(edits, name)()
        settle(window)
        after(name)


def replay(window, open_window, files, tmp_path):
    """Save the session, import the raw data afresh and open the session there."""
    files["save"] = str(tmp_path / "session.json")
    window.export_method()
    files["open"] = str(tmp_path / "manic_session_export" / "session.json")
    database.DB_FILE = tmp_path / "replay.db"
    database.init_db()
    target = load_window(open_window, window.analysis_mode)
    target.import_session()
    settle(target)
    # The integration method is an export option, which the session file does not hold.
    target.apply_use_legacy_integration(window.use_legacy_integration)
    settle(target)
    return target


def compare_books(before, after, found, label) -> None:
    if list(before) != list(after):
        found.append(f"{label}: sheets {list(before)} became {list(after)}")
        return
    for sheet, rows in before.items():
        others = after[sheet]
        if [len(r) for r in rows] != [len(r) for r in others]:
            found.append(f"{label}: {sheet} changed shape")
            continue
        changed = [
            f"R{r}C{c} {a} became {b}"
            for r, (row, other) in enumerate(zip(rows, others), 1)
            for c, (a, b) in enumerate(zip(row, other), 1)
            if a[1] != b[1]
            or not (close(a[0], b[0]) if isinstance(a[0], float) and isinstance(b[0], float) else a[0] == b[0])
        ]
        if changed:
            found.append(f"{label}: {sheet} differs in {len(changed)} cells, first {changed[0]}")


def check_boxes(boxes, faults) -> None:
    faults.extend(f"message box: {title}" for title in boxes if not title.startswith(EXPECTED_BOXES))


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("mode", MODES, ids=str)
def test_random_edits(mode, seed, open_window, boxes, files, tmp_path, faults, uncaught):
    window = load_window(open_window, mode)
    history = []

    def check(name):
        history.append(name)
        found = []
        compare_views(window, export(window, files, tmp_path / "now.xlsx"), found)
        faults.extend(f"after {' > '.join(history[-3:])}: {line}" for line in found)

    random_edits(window, random.Random(seed), STEPS, check)
    window.show_all_samples()
    for row in range(len(window.toolbar.compound_list.real_names())):
        window.toolbar.compound_list.setCurrentRow(row)
        settle(window)
        check("visit")

    before = export(window, files, tmp_path / "before.xlsx")
    tables = {name: table(sql) for name, sql in USER_TABLES.items()}
    target = replay(window, open_window, files, tmp_path)
    after = export(target, files, tmp_path / "after.xlsx")
    compare_books(before, after, faults, "replayed session")
    compare_views(target, after, faults)
    faults.extend(
        f"replayed session: {name} differ" for name, sql in USER_TABLES.items() if table(sql) != tables[name]
    )
    check_boxes(boxes, faults)


@pytest.mark.parametrize("mode", MODES, ids=str)
def test_reset_matches_a_fresh_import(mode, open_window, boxes, files, tmp_path, faults, uncaught):
    """After an edit and Reset every number is the one the raw data gave at first."""
    window = load_window(open_window, mode)
    before = export(window, files, tmp_path / "before.xlsx")
    form = window.toolbar.integration
    for row in range(len(window.toolbar.compound_list.real_names())):
        window.toolbar.compound_list.setCurrentRow(row)
        settle(window)
        compound = window.graph_view.get_current_compound()
        rt = read_compound_with_session(compound).retention_time
        form.findChild(type(form.tr_window_edit), "tr_input").setText(f"{rt + 0.12:.3f}")
        form.apply_button.click()
        settle(window)
        form.restore_button.click()
        settle(window)
        compare_views(window, export(window, files, tmp_path / "now.xlsx"), faults)
    if table("SELECT * FROM session_activity"):
        faults.append("Reset left a peak window behind")
    check_boxes(boxes, faults)
    compare_books(before, export(window, files, tmp_path / "after.xlsx"), faults, "after Reset")


@pytest.mark.parametrize("mode", MODES, ids=str)
def test_session_replaces_other_edits(mode, open_window, boxes, files, tmp_path, faults, uncaught):
    """Importing says it replaces the open session's edits, so none may survive it."""
    window = load_window(open_window, mode)
    rng = random.Random(11)
    random_edits(window, rng, 8)
    # A compound the session holds no window for, edited after it is saved.
    window.show_all_samples()
    window.graph_view.select_samples([])
    window.toolbar.integration.restore_button.click()
    settle(window)
    untouched = window.toolbar.compound_list.currentRow()
    before = export(window, files, tmp_path / "before.xlsx")
    tables = {name: table(sql) for name, sql in USER_TABLES.items()}
    files["save"] = str(tmp_path / "session.json")
    window.export_method()
    files["open"] = str(tmp_path / "manic_session_export" / "session.json")

    legacy = window.use_legacy_integration

    window.toolbar.compound_list.setCurrentRow(untouched)
    settle(window)
    Edits(window, rng).move_window()
    settle(window)
    random_edits(window, random.Random(12), 12)
    window.import_session()
    settle(window)
    window.apply_use_legacy_integration(legacy)
    settle(window)
    after = export(window, files, tmp_path / "after.xlsx")
    check_boxes(boxes, faults)
    if not any(e.startswith("Imported ") for e in boxes):
        faults.append(f"the session was not imported: {boxes[-3:]}")
    for name, sql in USER_TABLES.items():
        if table(sql) != tables[name]:
            faults.append(f"imported over other edits: {name} differ")
    compare_books(before, after, faults, "imported over other edits")
