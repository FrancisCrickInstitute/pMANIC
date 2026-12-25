# In src/manic/utils/workers.py
import os
import threading

from PySide6.QtCore import QObject, Signal, Slot

from manic.constants import DEFAULT_MASS_TOLERANCE
from manic.io.eic_importer import (
    NothingToRegenerateError,
    import_eics,
    regenerate_all_eics_with_mass_tolerance,
    regenerate_compound_eics,
)
from manic.models.session_activity import PendingRegeneration
from manic.processors.eic_correction_manager import ensure_corrections_for_export
from manic.utils.update_check import check_for_update


class UpdateCheckWorker(QObject):
    # Signal emits: (success, has_update, latest_version_str, download_url)
    result = Signal(bool, bool, str, str)

    def __init__(self):
        super().__init__()
        # Daemon, not QThread: quitting must not wait on the network or abort over a live QThread.
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def isRunning(self):
        return self._thread.is_alive()

    def _run(self):
        outcome = check_for_update()
        try:
            self.result.emit(
                outcome.success, outcome.has_update, outcome.latest_version, outcome.url
            )
        except RuntimeError:
            pass  # The app quit while the check ran; nobody is left to tell.


class RecentFilesCheckWorker(QObject):
    result = Signal(list)  # paths no longer on disk

    def __init__(self, paths: list[str]):
        super().__init__()
        self._paths = paths

    def start(self):
        # Daemon, as above: a path on a dead share can block for minutes.
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        missing = [path for path in self._paths if not os.path.exists(path)]
        try:
            self.result.emit(missing)
        except RuntimeError:
            pass  # The app quit while the check ran.


class CdfImportWorker(QObject):
    progress = Signal(int, int)  # current, total
    finished = Signal(int)  # rows inserted
    failed = Signal(str)

    def __init__(self, directory: str, mass_tolerance: float = 0.2):
        super().__init__()
        self._directory = directory
        self._mass_tolerance = mass_tolerance

    @Slot()
    def run(self):
        try:
            count = import_eics(
                self._directory,
                mass_tol=self._mass_tolerance,
                progress_cb=self.progress.emit,  # <- hand in the signal
            )
            self.finished.emit(count)
        except Exception as exc:
            self.failed.emit(str(exc))


class EicRegenerationWorker(QObject):
    progress = Signal(int, int)  # current, total
    finished = Signal(int)  # eics regenerated
    failed = Signal(str)

    def __init__(
        self,
        compound_name: str,
        tr_window: float | dict[str, float],
        sample_names: list,
        retention_time: float | dict[str, float],
        pending_regeneration: PendingRegeneration | None = None,
        mass_tol: float = DEFAULT_MASS_TOLERANCE,
    ):
        super().__init__()
        self._mass_tol = mass_tol
        self._compound_name = compound_name
        self._tr_window = tr_window
        self._sample_names = sample_names
        self._retention_time = retention_time
        self.pending_regeneration = pending_regeneration

    @Slot()
    def run(self):
        try:
            count = regenerate_compound_eics(
                compound_name=self._compound_name,
                tr_window=self._tr_window,
                sample_names=self._sample_names,
                mass_tol=self._mass_tol,
                progress_cb=self.progress.emit,
                retention_time=self._retention_time,
                pending_regeneration=self.pending_regeneration,
            )
            self.finished.emit(count)
        except Exception as exc:
            self.failed.emit(str(exc))


class MassToleranceReloadWorker(QObject):
    progress = Signal(int, int)  # current, total
    finished = Signal(int, list)  # eics regenerated, samples that failed
    failed = Signal(str, bool)  # error, whether EICs may already be replaced

    def __init__(self, mass_tol: float, rt_window: float = 0.2, sample_names=None):
        super().__init__()
        self._mass_tol = mass_tol
        self._rt_window = rt_window
        self._sample_names = sample_names

    @Slot()
    def run(self):
        try:
            count, failed_samples = regenerate_all_eics_with_mass_tolerance(
                mass_tol=self._mass_tol,
                rt_window=self._rt_window,
                progress_cb=self.progress.emit,
                sample_names=self._sample_names,
            )
            self.finished.emit(count, failed_samples)
        except Exception as exc:
            self.failed.emit(str(exc), not isinstance(exc, NothingToRegenerateError))


class ExportWorker(QObject):
    progress = Signal(int)
    finished = Signal(bool)
    failed = Signal(str)

    def __init__(
        self,
        exporter,
        path: str,
        use_legacy_integration: bool = False,
        include_carbon_enrichment: bool = False,
    ):
        super().__init__()
        self._exporter = exporter
        self._path = path
        self._use_legacy_integration = use_legacy_integration
        self._include_carbon_enrichment = include_carbon_enrichment
        self._cancel_event = threading.Event()

    def cancel(self):
        self._cancel_event.set()

    def _progress_cb(self, value):
        self.progress.emit(value)
        return not self._cancel_event.is_set()

    @Slot()
    def run(self):
        try:
            ensure_corrections_for_export()
            success = self._exporter.export_to_excel(
                self._path,
                self._progress_cb,
                use_legacy_integration=self._use_legacy_integration,
                include_carbon_enrichment=self._include_carbon_enrichment,
            )
            self.finished.emit(success)
        except Exception as exc:
            self.failed.emit(str(exc))
