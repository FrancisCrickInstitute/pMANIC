import sys
from types import SimpleNamespace

import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QDialog

from manic.models.analysis import AnalysisMode
from manic.ui import add_compound_dialog
from manic.utils import workers
from manic.utils.update_check import UpdateCheckResult

from conftest import _make_window


def _run_deferred_deletes():
    # processEvents() alone never runs them.
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_closed_dialogs_do_not_stay_under_the_window(qapp, monkeypatch):
    opened = []

    class Dialog(QDialog):
        def __init__(self, *args, parent=None, **_kwargs):
            super().__init__(parent or args[0])
            opened.append(self)

        def exec(self):
            return QDialog.Rejected

    # Stubbed before it loads: matplotlib's Qt backend needs a display to import.
    monkeypatch.setitem(
        sys.modules,
        "manic.ui.detailed_plot_dialog",
        SimpleNamespace(DetailedPlotDialog=Dialog),
    )
    monkeypatch.setattr(add_compound_dialog, "AddCompoundDialog", Dialog)
    window = _make_window(monkeypatch)
    window.graph_view._show_detailed_view("Alanine", "S1")
    window.show_add_compound_dialog()
    window.show_post_load_checklist()
    opened.append(window._post_load_checklist)
    window.show_post_load_checklist()

    _run_deferred_deletes()

    assert [shiboken6.isValid(dialog) for dialog in opened] == [False] * 3
    assert shiboken6.isValid(window._post_load_checklist)


def test_new_session_frees_the_old_window_and_its_update_check(qapp, monkeypatch):
    old = _make_window(monkeypatch)
    old.show()
    check = workers.UpdateCheckWorker()
    check.result.connect(old._on_update_check_finished)
    monkeypatch.setattr(
        workers, "check_for_update", lambda: UpdateCheckResult(True, True, "99.0.0", "url")
    )
    prompts = []
    monkeypatch.setattr(
        type(old), "_prompt_to_update", lambda self, *_answer: prompts.append(self)
    )

    old.new_analysis_session(preset_mode=AnalysisMode.UNLABELLED)
    _run_deferred_deletes()
    check.start()
    check._thread.join()
    qapp.processEvents()

    new = QApplication.instance()._manic_main_window
    assert not shiboken6.isValid(old)
    assert shiboken6.isValid(new) and new.isVisible()
    assert prompts == []
    new._skip_close_guard = True
    new.close()
