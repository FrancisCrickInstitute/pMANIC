from __future__ import annotations

import functools
import hashlib
import logging
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Sequence

import numpy as np

from manic.models.database import get_connection
from manic.io.mm_matching import (
    parse_mm_tokens,
    resolve_mm_samples_from_names,
)
from manic.validation.peak_verdict import PeakReview, PeakVerdict, resolve_verdict
from manic.validation.unlabelled_identity import quantifier_apex_time
from manic.processors import chromatographic_peak_deconvolution as _deconv
from manic.processors import fit_prefetch as _fit_prefetch
from manic.processors import rust_fitter
from manic.processors.chromatographic_peak_deconvolution import (
    chromatographic_peak_deconvolution_enabled,
    deconvolve_channel_matrix,
    get_deconvolution_fit_cache_info,
    has_cached_fits,
)
from manic.processors.integration import (
    calculate_peak_areas,
    integrate_bundle_areas,
)
from manic.processors.natural_abundance_correction import (
    NaturalAbundanceCorrectionError,
    NaturalAbundanceCorrector,
)

logger = logging.getLogger(__name__)

# Minimum number of integration tasks before a process pool is worth its
# spawn/pickle startup cost; below this the bulk export stays on threads.
_PROCESS_POOL_MIN_TASKS = 64

# Per-worker-process DataProvider, created lazily on first task in that worker
# and reused for every subsequent task. It carries no shared mutable state
# beyond a (per-process) natural-abundance corrector, so a fresh instance is
# equivalent to the main one for integration purposes.
_WORKER_PROVIDER: Optional["DataProvider"] = None

# Finished (raw areas, corrected areas, observed RT) of every integration task in
# this process, least recently used first, so a repeat export refits only what changed.
# shortcut: holds two full sets of 300 samples x 100 compounds (about 32 MB); a study
# larger than the limit refits as if nothing was stored, raise it when one appears.
_MAX_FINISHED_RESULTS = 60_000
_finished_results: Dict[bytes, tuple] = {}
_finished_results_lock = threading.Lock()


def _result_key(use_legacy: bool, task) -> bytes:
    """Digest of everything ``_run_integration`` reads for ``task``.

    The whole row goes in, so a setting added to the bulk query reaches the key.
    """
    row, y_blob = task
    settings = {name: value for name, value in row.items() if name != "x_axis"}
    digest = hashlib.blake2b(digest_size=16)
    digest.update(
        repr(
            (bool(use_legacy), rust_fitter.is_available(), len(row["x_axis"]), settings)
        ).encode()
    )
    digest.update(row["x_axis"])
    digest.update(y_blob)
    return digest.digest()


def _find_result(use_legacy: bool, task) -> Optional[tuple]:
    key = _result_key(use_legacy, task)
    with _finished_results_lock:
        stored = _finished_results.pop(key, None)
        if stored is None:
            return None
        _finished_results[key] = stored
    row, _ = task
    areas, corrected_areas, observed_rt = stored
    return (
        row["sample_name"],
        row["compound_name"],
        list(areas),
        list(corrected_areas),
        observed_rt,
    )


def _store_result(use_legacy: bool, task, result: tuple) -> None:
    _, _, areas, corrected_areas, observed_rt = result
    if not corrected_areas:  # a failed integration or correction is tried again
        return
    key = _result_key(use_legacy, task)
    with _finished_results_lock:
        _finished_results[key] = (tuple(areas), tuple(corrected_areas), observed_rt)
        if len(_finished_results) > _MAX_FINISHED_RESULTS:
            del _finished_results[next(iter(_finished_results))]


def _row_channel_count(row) -> Optional[int]:
    try:
        value = row["channel_count"]
    except (KeyError, IndexError):
        return None
    if value is None or int(value) <= 0:
        return None
    return int(value)


def _run_integration(provider: "DataProvider", use_legacy: bool, task) -> tuple:
    """Integrate one (sample, compound) task using ``provider``.

    Shared by the thread path (``provider`` is the main instance) and the
    process path (``provider`` is the per-process worker instance), so the
    integration/deconvolution logic lives in exactly one place. ``task`` carries
    only picklable data: the row as a plain dict and the compressed intensity blob.
    """
    row, y_blob = task
    time_data = np.frombuffer(zlib.decompress(row['x_axis']), dtype=np.float64)
    intensity_data = np.frombuffer(zlib.decompress(y_blob), dtype=np.float64)
    baseline_flag = bool(row['baseline_correction']) if row['baseline_correction'] else False
    areas, corrected_areas = (
        provider._calculate_raw_and_corrected_areas_from_raw_component(
            time_data,
            intensity_data,
            row,
            use_legacy=use_legacy,
            baseline_correction=baseline_flag,
        )
    )
    observed_rt = None
    if row.get('has_quantifier'):
        observed_rt = quantifier_apex_time(
            time_data,
            intensity_data,
            _row_channel_count(row) or 1,
            expected_rt=row['retention_time'],
            loffset=row['loffset'],
            roffset=row['roffset'],
        )
    return row['sample_name'], row['compound_name'], areas, corrected_areas, observed_rt


def _integrate_task(item) -> tuple:
    """Module-level worker entry for ProcessPoolExecutor (must be picklable)."""
    global _WORKER_PROVIDER
    use_legacy, task = item
    if _WORKER_PROVIDER is None:
        _WORKER_PROVIDER = DataProvider(use_legacy_integration=use_legacy)
    elif _WORKER_PROVIDER.use_legacy_integration != use_legacy:
        _WORKER_PROVIDER.set_use_legacy_integration(use_legacy)
    return _run_integration(_WORKER_PROVIDER, use_legacy, task)


class DataProvider:
    """
    Centralizes database access, data loading, and caching for exports.
    """

    def __init__(
        self,
        *,
        use_legacy_integration: bool = False,
    ):
        self.use_legacy_integration = use_legacy_integration
        self._mrrf_cache: Dict[str, Dict[str, float]] = {}
        self._mrrf_assumed_cache: Dict[str, set] = {}
        self._background_ratios_cache: Dict[str, Dict[str, float]] = {}
        self._bulk_sample_data_cache: Dict[str, Dict[str, List[float]]] = {}
        self._bulk_raw_sample_data_cache: Dict[str, Dict[str, List[float]]] = {}
        self._bulk_observed_rt_cache: Dict[str, Dict[str, Optional[float]]] = {}
        self._targeted_area_cache: Dict[tuple, List[float]] = {}
        self._has_quantifier_cache: Dict[str, bool] = {}
        self._active_samples_cache: Optional[List[str]] = None
        self._corrector_local = threading.local()
        self._cache_valid: bool = False

    def set_use_legacy_integration(self, use_legacy: bool) -> None:
        if self.use_legacy_integration != use_legacy:
            self.use_legacy_integration = use_legacy
            self.invalidate_cache()

    def invalidate_cache(self) -> None:
        self._mrrf_cache.clear()
        self._mrrf_assumed_cache.clear()
        self._background_ratios_cache.clear()
        self._bulk_sample_data_cache.clear()
        self._bulk_raw_sample_data_cache.clear()
        self._bulk_observed_rt_cache.clear()
        self._targeted_area_cache.clear()
        self._has_quantifier_cache.clear()
        self._active_samples_cache = None
        self._cache_valid = False

    def seed_compound_raw_areas(
        self,
        compound_name: str,
        raw_areas_by_sample: Dict[str, List[float]],
        compounds_by_sample: Dict[str, object],
    ) -> None:
        """Populate the per-compound cache from raw areas already integrated on screen.

        Uses the same ``_corrected_or_empty`` path and raw DB ``label_type`` as
        ``_compute_compound_areas`` so peak-verdict areas cannot diverge from
        the provider.
        """
        raw_label_type = None
        loaded_label_type = False
        for sample_name, raw_areas in raw_areas_by_sample.items():
            compound = compounds_by_sample.get(sample_name)
            if compound is None:
                continue
            self._has_quantifier_cache[compound_name] = bool(
                compound.is_unlabelled_target
            )
            if self._cache_valid:
                continue
            label_atoms = compound.label_atoms or 0
            if label_atoms > 0:
                if not loaded_label_type:
                    with get_connection() as conn:
                        db_row = conn.execute(
                            "SELECT label_type FROM compounds "
                            "WHERE compound_name = ? AND deleted = 0 LIMIT 1",
                            (compound_name,),
                        ).fetchone()
                    raw_label_type = (
                        db_row["label_type"] if db_row is not None else compound.label_type
                    )
                    loaded_label_type = True
                if len(raw_areas) != label_atoms + 1:
                    seeded: List[float] = []
                else:
                    row = {
                        "compound_name": compound_name,
                        "sample_name": sample_name,
                        "formula": compound.formula,
                        "label_type": raw_label_type,
                        "label_atoms": label_atoms,
                        "tbdms": compound.tbdms,
                        "meox": compound.meox,
                        "me": compound.me,
                    }
                    seeded = self._corrected_or_empty(raw_areas, row)
            else:
                seeded = list(raw_areas)
            self._targeted_area_cache[(sample_name, compound_name)] = seeded

    def get_all_compounds(self) -> List[dict]:
        with get_connection() as conn:
            sql = (
                "SELECT c.compound_name, c.label_atoms, c.mass0, c.retention_time, c.loffset, c.roffset, "
                "amount_in_std_mix, int_std_amount, mm_files, formula, baseline_correction "
                ", COALESCE(NULLIF((SELECT COUNT(*) FROM compound_ions ci "
                "WHERE ci.compound_name = c.compound_name), 0), c.label_atoms + 1) AS channel_count "
                "FROM compounds c WHERE c.deleted=0 ORDER BY c.id"
            )
            return list(conn.execute(sql))

    def get_all_samples(self) -> List[str]:
        with get_connection() as conn:
            return [row["sample_name"] for row in conn.execute(
                "SELECT sample_name FROM samples WHERE deleted=0 ORDER BY sample_name"
            )]

    def resolve_mm_samples(self, mm_files_field: Optional[str]) -> List[str]:
        """Resolve MM sample patterns to concrete sample names.

        Shared handling (manic.io.mm_matching), so every resolver selects the
        same files:
        - Accept comma/semicolon/tab/newline separated tokens
        - Support '*' wildcards anywhere; every other character is literal
        - Case-insensitive matching
        - Deduplicate results
        """
        tokens = parse_mm_tokens(mm_files_field)
        if not tokens:
            return []
        names = self._active_samples_cache
        if names is None:
            with get_connection() as conn:
                names = [
                    row["sample_name"]
                    for row in conn.execute(
                        "SELECT sample_name FROM samples WHERE deleted=0"
                    )
                ]
            if self._cache_valid:
                self._active_samples_cache = names
        return resolve_mm_samples_from_names(mm_files_field, names)

    def load_bulk_sample_data(
        self, progress_callback=None
    ) -> Dict[str, Dict[str, List[float]]]:
        """
        Load all sample data at once for improved performance during exports.
        
        This method pre-loads mixed data (corrected for labeled compounds, raw for unlabeled)
        for all samples and compounds in a single database query, avoiding the overhead of 
        repeated database calls during export operations.

        Args:
            progress_callback: Optional callable invoked with an integer 0-100 as
                integration/deconvolution of the dataset proceeds. This phase runs
                before the export's sheet-writing progress, so callers can surface
                it instead of appearing to hang.

        Returns:
            Dictionary mapping sample names to compound data dictionaries.
            Each compound dictionary maps compound names to lists of isotopologue peak areas.
        """
        if self._cache_valid:
            logger.debug("Using cached bulk sample data (corrected)")
            if progress_callback:
                progress_callback(100)
            return self._bulk_sample_data_cache

        load_start = time.perf_counter()
        logger.info("Loading all sample data in bulk (corrected)...")
        raw_data: Dict[str, Dict[str, List[float]]] = {}
        corrected_data: Dict[str, Dict[str, List[float]]] = {}
        observed_rt_data: Dict[str, Dict[str, Optional[float]]] = {}

        with get_connection() as conn:
            query_start = time.perf_counter()
            samples = [row['sample_name'] for row in conn.execute(
                "SELECT sample_name FROM samples WHERE deleted=0 ORDER BY sample_name"
            )]

            for sample_name in samples:
                raw_data[sample_name] = {}
                corrected_data[sample_name] = {}
                observed_rt_data[sample_name] = {}

            # Always load raw data first (needed for both scenarios)
            raw_eic_query = """
                SELECT e.sample_name, e.compound_name, e.x_axis, e.y_axis,
                       c.label_atoms,
                       COALESCE(NULLIF((SELECT COUNT(*) FROM compound_ions ci
                                 WHERE ci.compound_name = c.compound_name), 0),
                                c.label_atoms + 1) AS channel_count,
                       EXISTS(SELECT 1 FROM compound_ions ci
                              WHERE ci.compound_name = c.compound_name
                                AND ci.role = 'quantifier') AS has_quantifier,
                       COALESCE(sa.retention_time, c.retention_time) as retention_time,
                       COALESCE(sa.loffset, c.loffset) as loffset,
                       COALESCE(sa.roffset, c.roffset) as roffset,
                       c.baseline_correction as baseline_correction,
                       c.deconvolution_level as deconvolution_level,
                       COALESCE(sft.fit_type, c.deconvolution_fit_type) AS deconvolution_fit_type,
                       c.deconvolution_noise_gate as deconvolution_noise_gate,
                       c.formula as formula,
                       c.label_type as label_type,
                       c.tbdms as tbdms,
                       c.meox as meox,
                       c.me as me
                FROM eic e 
                JOIN compounds c ON e.compound_name = c.compound_name
                LEFT JOIN session_activity sa 
                    ON e.compound_name = sa.compound_name 
                    AND e.sample_name = sa.sample_name 
                    AND sa.sample_deleted = 0
                LEFT JOIN sample_fit_type sft
                    ON sft.compound_name = c.compound_name
                    AND sft.sample_name = e.sample_name
                WHERE e.deleted = 0 AND c.deleted = 0
                ORDER BY e.sample_name, e.compound_name
            """

            # Load all rows up front (cheap), then integrate/deconvolve them in
            # parallel. Each row is integrated with that compound's own settings,
            # so results are identical to the sequential path - this only spreads
            # the work (mainly the curve fits, which release the GIL) across cores.
            raw_rows = list(conn.execute(raw_eic_query))
            query_time = time.perf_counter() - query_start

            # Cache each compound's label_atoms so the corrected-data fallback can
            # look it up without opening a fresh DB connection per compound.
            compound_labels: Dict[str, int] = {}

            task_start = time.perf_counter()
            tasks: list[tuple] = []
            # Count only the tasks that actually run a (CPU-heavy) curve fit, so
            # the process-pool decision is based on real fitting work rather than
            # the total task count. A large but deconvolution-off export is cheap
            # trapezoid integration and should stay on threads.
            deconv_task_count = 0
            for row in raw_rows:
                sample_name = row['sample_name']
                compound_name = row['compound_name']
                label_atoms = row['label_atoms'] or 0
                compound_labels[compound_name] = label_atoms
                self._has_quantifier_cache[compound_name] = bool(row['has_quantifier'])
                if sample_name not in raw_data:
                    continue
                row_dict = dict(row)
                y_blob = row_dict.pop('y_axis')
                tasks.append((row_dict, y_blob))
                if chromatographic_peak_deconvolution_enabled(row['deconvolution_level']):
                    deconv_task_count += 1

            task_time = time.perf_counter() - task_start
            total = max(1, len(tasks))
            use_legacy = self.use_legacy_integration

            cancel_exc = None
            processed = 0

            def _record_result(item: tuple) -> None:
                nonlocal processed, cancel_exc
                sample_name, compound_name, areas, corrected_areas, obs_rt = item
                raw_data[sample_name][compound_name] = areas
                if corrected_areas:
                    corrected_data[sample_name][compound_name] = corrected_areas
                if self._has_quantifier_cache.get(compound_name):
                    observed_rt_data[sample_name][compound_name] = obs_rt
                processed += 1
                if progress_callback and processed % 25 == 0:
                    try:
                        progress_callback(int(processed / total * 100))
                    except Exception as exc:
                        cancel_exc = exc

            def consume(results) -> None:
                try:
                    for task, item in zip(pending_tasks, results):
                        _record_result(item)
                        _store_result(use_legacy, task, item)
                        if cancel_exc is not None:
                            break
                finally:
                    results.close()

            max_workers = _fit_prefetch.pool_worker_count()
            integration_start = time.perf_counter()
            fit_cache_before = get_deconvolution_fit_cache_info()

            # Take the finished results of earlier exports first.
            reused_from_cache = 0
            missing_tasks = []
            for task in tasks:
                if cancel_exc is not None:
                    break
                stored = _find_result(use_legacy, task)
                if stored is None:
                    missing_tasks.append(task)
                    continue
                _record_result(stored)
                reused_from_cache += 1
                if chromatographic_peak_deconvolution_enabled(
                    task[0]['deconvolution_level']
                ):
                    deconv_task_count -= 1
            tasks = missing_tasks

            # Reuse in-process cached fits built during browsing before sending
            # remaining misses to worker processes. Skip probing on a cold cache.
            pending_tasks = tasks
            pending_deconv_count = deconv_task_count
            if deconv_task_count > 0 and has_cached_fits():
                pending_tasks = []
                pending_deconv_count = 0
                _deconv._probe.keys = []
                try:
                    for task in tasks:
                        if cancel_exc is not None:
                            break
                        _deconv._probe.keys.clear()
                        result = _run_integration(self, use_legacy, task)
                        if not _deconv._probe.keys:
                            _record_result(result)
                            _store_result(use_legacy, task, result)
                            reused_from_cache += 1
                        else:
                            pending_tasks.append(task)
                            if chromatographic_peak_deconvolution_enabled(
                                task[0]['deconvolution_level']
                            ):
                                pending_deconv_count += 1
                finally:
                    _deconv._probe.keys = None

            # The per-window curve fit is GIL-bound (a Python residual driving
            # scipy.least_squares), so threads barely parallelise it. When there
            # is enough *deconvolution* work we fan the fits out to the shared
            # warm worker pool for true multicore scaling; otherwise we stay on
            # threads.
            ran_with_processes = False
            if cancel_exc is None and pending_tasks:
                if pending_deconv_count >= _PROCESS_POOL_MIN_TASKS:
                    pool = None
                    try:
                        _fit_prefetch.cancel_background_prefetch()
                        pool = _fit_prefetch.start_pool()
                        chunksize = max(
                            1,
                            min(32, len(pending_tasks) // max(1, max_workers * 4)),
                        )
                        work = [(use_legacy, t) for t in pending_tasks]
                        consume(pool.map(_integrate_task, work, chunksize=chunksize))
                        ran_with_processes = True
                    except Exception:
                        if pool is not None:
                            _fit_prefetch.reset_pool(pool)
                        logger.warning(
                            "Process-pool export integration failed; "
                            "falling back to threads",
                            exc_info=True,
                        )
                if not ran_with_processes and cancel_exc is None:
                    processed = reused_from_cache
                    with ThreadPoolExecutor(max_workers=max_workers) as executor:
                        consume(
                            executor.map(
                                functools.partial(_run_integration, self, use_legacy),
                                pending_tasks,
                            )
                        )
            if cancel_exc is not None:
                raise cancel_exc
            integration_time = time.perf_counter() - integration_start
            fit_cache_after = get_deconvolution_fit_cache_info()
            logger.info(
                "Bulk export integration used %s (workers=%d, tasks=%d, reused_cached=%d) in %.2fs",
                "processes" if ran_with_processes else "threads",
                max_workers,
                len(pending_tasks),
                reused_from_cache,
                integration_time,
            )

            fallback_start = time.perf_counter()
            fallback_count = 0
            labeled_fallback_count = 0
            for sample_name, compounds_map in raw_data.items():
                corrected_map = corrected_data.setdefault(sample_name, {})
                for compound_name, areas in compounds_map.items():
                    if compound_name not in corrected_map:
                        is_labeled = compound_labels.get(compound_name, 0) > 0
                        if is_labeled:
                            labeled_fallback_count += 1
                            logger.error(
                                "Labeled compound '%s' in sample '%s' "
                                "has no corrected data available",
                                compound_name,
                                sample_name,
                            )
                            continue
                        corrected_map[compound_name] = areas
                        fallback_count += 1
            fallback_time = time.perf_counter() - fallback_start

        self._bulk_raw_sample_data_cache = raw_data
        self._bulk_sample_data_cache = corrected_data
        self._bulk_observed_rt_cache = observed_rt_data
        self._active_samples_cache = list(samples)
        self._cache_valid = True
        if progress_callback:
            progress_callback(100)
        total_time = time.perf_counter() - load_start
        logger.info(
            "Bulk export load completed in %.2fs "
            "(samples=%d, raw_rows=%d, tasks=%d)",
            total_time,
            len(raw_data),
            len(raw_rows),
            total,
        )
        logger.info(
            "Bulk export load timing: db_query=%.2fs, task_build=%.2fs, "
            "parallel_integrate=%.2fs, fallback_fill=%.2fs "
            "(fallbacks=%d, labeled_fallbacks=%d, workers=%d)",
            query_time,
            task_time,
            integration_time,
            fallback_time,
            fallback_count,
            labeled_fallback_count,
            max_workers,
        )
        if ran_with_processes:
            # Fits ran in worker processes, each with its own cache, so the
            # parent's before/after counts do not reflect the work done here.
            logger.info(
                "Deconvolution fit cache: fits ran in worker processes "
                "(per-worker caches); parent cache unchanged (%s)",
                fit_cache_after,
            )
        else:
            logger.info(
                "Deconvolution fit cache during bulk load: before=%s after=%s",
                fit_cache_before,
                fit_cache_after,
            )
        logger.info(f"Loaded data for {len(raw_data)} samples (corrected)")
        logger.debug(f"Raw cache compounds per sample: {[(s, len(compounds)) for s, compounds in raw_data.items()]}")
        logger.debug(f"Corrected cache compounds per sample: {[(s, len(compounds)) for s, compounds in corrected_data.items()]}")
        return self._bulk_sample_data_cache

    def get_sample_raw_data(self, sample_name: str) -> Dict[str, List[float]]:
        # Ensure caches are populated to avoid redundant decompression/integration
        self.load_bulk_sample_data()
        if sample_name in self._bulk_raw_sample_data_cache:
            return self._bulk_raw_sample_data_cache[sample_name]

        # Fallback for samples not covered by the bulk load (e.g., deleted mid-run)
        sample_data: Dict[str, List[float]] = {}
        with get_connection() as conn:
            eic_query = (
                "SELECT e.compound_name, e.x_axis, e.y_axis, c.label_atoms, c.retention_time, "
                "c.loffset, c.roffset, c.baseline_correction, "
                "c.deconvolution_level, "
                "COALESCE(sft.fit_type, c.deconvolution_fit_type) AS deconvolution_fit_type, "
                "c.deconvolution_noise_gate, "
                "COALESCE(NULLIF((SELECT COUNT(*) FROM compound_ions ci "
                "WHERE ci.compound_name = c.compound_name), 0), c.label_atoms + 1) AS channel_count "
                "FROM eic e JOIN compounds c ON e.compound_name = c.compound_name "
                "LEFT JOIN sample_fit_type sft "
                "  ON sft.compound_name = c.compound_name AND sft.sample_name = e.sample_name "
                "WHERE e.sample_name = ? AND e.deleted = 0 AND c.deleted = 0 "
                "ORDER BY e.compound_name"
            )
            for row in conn.execute(eic_query, (sample_name,)):
                compound_name = row['compound_name']
                label_atoms = row['label_atoms']
                retention_time = row['retention_time']
                loffset = row['loffset']
                roffset = row['roffset']
                baseline_flag = bool(row['baseline_correction']) if row['baseline_correction'] else False
                time_data = np.frombuffer(zlib.decompress(row['x_axis']), dtype=np.float64)
                intensity_data = np.frombuffer(zlib.decompress(row['y_axis']), dtype=np.float64)
                areas = calculate_peak_areas(
                    time_data,
                    intensity_data,
                    label_atoms,
                    retention_time,
                    loffset,
                    roffset,
                    channel_count=row["channel_count"],
                    use_legacy=self.use_legacy_integration,
                    baseline_correction=baseline_flag,
                    chromatographic_peak_deconvolution_stringency=row['deconvolution_level'],
                    chromatographic_peak_deconvolution_fit_type=row['deconvolution_fit_type'],
                    chromatographic_peak_deconvolution_noise_gate=row['deconvolution_noise_gate'],
                )
                sample_data[compound_name] = areas
        return sample_data

    def get_sample_corrected_data(self, sample_name: str) -> Dict[str, List[float]]:
        bulk = self.load_bulk_sample_data()
        return bulk.get(sample_name, {})

    def get_compound_total_area(self, sample_name: str, compound_name: str) -> float:
        """
        Get the analytical response used to quantify a compound in a sample.

        Labelled compounds use the sum across M+0...M+n. Unlabelled targeted
        compounds use the Q-ion area only; qualifier ions provide identity evidence and
        must never contribute to the reported response.

        Args:
            sample_name: Name of the sample to query
            compound_name: Name of the compound to query

        Returns:
            Quantification response, or 0.0 if the compound is not found

        Example:
            If compound has isotopologue areas [100.0, 50.0, 25.0], returns 175.0
        """
        # Use the per-compound path (targeted cache) rather than forcing a
        # full-dataset bulk integration for interactive callers.
        areas = self.get_compound_areas(sample_name, compound_name)
        if not areas:
            return 0.0
        # Cached with the areas: export validation asks once per cell.
        has_quantifier = self._has_quantifier_cache.get(compound_name)
        if has_quantifier is None:
            with get_connection() as conn:
                has_quantifier = conn.execute(
                    "SELECT 1 FROM compound_ions "
                    "WHERE compound_name = ? AND role = 'quantifier' LIMIT 1",
                    (compound_name,),
                ).fetchone() is not None
            self._has_quantifier_cache[compound_name] = has_quantifier
        return float(areas[0] if has_quantifier else sum(areas))

    def get_compound_isotope_area(
        self, sample_name: str, compound_name: str, isotope_index: int
    ) -> float:
        """Get the selected isotopologue area (M+isotope_index) for a compound."""
        if isotope_index < 0:
            return 0.0

        sample_data = self.get_sample_corrected_data(sample_name)
        areas = sample_data.get(compound_name, [])
        if not areas or isotope_index >= len(areas):
            return 0.0
        return float(areas[isotope_index])

    def get_compound_areas(
        self, sample_name: str, compound_name: str
    ) -> List[float]:
        """Compute one compound's isotopologue areas for one sample.

        This mirrors the bulk loader's per-compound logic (corrected areas for
        labeled compounds, raw otherwise; session-override RT/offsets and the
        compound's deconvolution settings) but only for the requested compound.
        It exists so interactive peak-area validation does not have to integrate
        and deconvolve the *entire* dataset just to compare one displayed
        compound against the internal standard. If the full bulk cache happens to
        be populated already, it is reused.
        """
        if self._cache_valid:
            return self._bulk_sample_data_cache.get(sample_name, {}).get(
                compound_name, []
            )

        cache_key = (sample_name, compound_name)
        if cache_key in self._targeted_area_cache:
            return self._targeted_area_cache[cache_key]

        areas = self._compute_compound_areas(sample_name, compound_name)
        self._targeted_area_cache[cache_key] = areas
        return areas

    def assess_unlabelled_identity(self, sample_name: str, compound_name: str):
        """Return RT and qualifier-ratio QC for one targeted compound."""

        from manic.io.compound_reader import read_compound_with_session
        from manic.io.eic_reader import read_eic

        compound = read_compound_with_session(compound_name, sample_name)
        if not compound.is_unlabelled_target:
            raise ValueError(
                f"{compound_name!r} does not have quantifier/qualifier channels"
            )
        eic = read_eic(sample_name, compound)
        return self._assess_identity(sample_name, compound, eic)

    def assess_unlabelled_identity_by_sample(
        self, compound_name: str, sample_names: Sequence[str]
    ) -> dict:
        """``assess_unlabelled_identity`` for many samples, reading the
        compound, its overrides, and the EICs in a few batched queries.

        Each sample maps to its QC result, or to the exception the single
        call would have raised.
        """
        from manic.io.compound_reader import read_compounds_with_session
        from manic.io.eic_reader import read_eics_batch
        from manic.validation.unlabelled_identity import assess_identity

        try:
            compounds = read_compounds_with_session(compound_name, list(sample_names))
            first = next(iter(compounds.values()), None)
            if first is not None and not first.is_unlabelled_target:
                raise ValueError(
                    f"{compound_name!r} does not have quantifier/qualifier channels"
                )
            samples_needing_eic = [
                sample_name
                for sample_name in sample_names
                if not (
                    self._cache_valid
                    and compound_name in self._bulk_observed_rt_cache.get(sample_name, {})
                )
            ]
            eics = (
                {
                    eic.sample_name: eic
                    for eic in read_eics_batch(samples_needing_eic, first)
                }
                if first is not None and samples_needing_eic
                else {}
            )
        except Exception:
            # One unreadable sample must not fail the others: read one by one.
            results: dict = {}
            for sample_name in sample_names:
                try:
                    results[sample_name] = self.assess_unlabelled_identity(
                        sample_name, compound_name
                    )
                except Exception as exc:
                    results[sample_name] = exc
            return results

        results: dict = {}
        for sample_name in sample_names:
            cached_rts = (
                self._bulk_observed_rt_cache.get(sample_name, {})
                if self._cache_valid
                else {}
            )
            if compound_name in cached_rts:
                compound = compounds[sample_name]
                try:
                    results[sample_name] = assess_identity(
                        self.get_compound_areas(sample_name, compound_name),
                        compound.analysis_channels,
                        expected_rt=compound.retention_time,
                        observed_rt=cached_rts[compound_name],
                        rt_tolerance=compound.rt_tolerance,
                    )
                except Exception as exc:
                    results[sample_name] = exc
                continue
            eic = eics.get(sample_name)
            if eic is None:
                results[sample_name] = LookupError(
                    f"EIC not found for {compound_name} in {sample_name}"
                )
                continue
            try:
                results[sample_name] = self._assess_identity(
                    sample_name, compounds[sample_name], eic
                )
            except Exception as exc:
                results[sample_name] = exc
        return results

    def _assess_identity(self, sample_name: str, compound, eic, areas=None):
        from manic.validation.unlabelled_identity import assess_identity

        compound_name = compound.compound_name
        observed_rt = quantifier_apex_time(
            eic.time,
            eic.intensity,
            compound.channel_count,
            expected_rt=compound.retention_time,
            loffset=compound.loffset,
            roffset=compound.roffset,
        )
        return assess_identity(
            areas if areas is not None else self.get_compound_areas(sample_name, compound_name),
            compound.analysis_channels,
            expected_rt=compound.retention_time,
            observed_rt=observed_rt,
            rt_tolerance=compound.rt_tolerance,
        )

    def assess_unlabelled_identities(
        self,
        compound_name: str,
        sample_names: Sequence[str],
        *,
        eics_by_sample: Optional[Dict[str, object]] = None,
        areas_by_sample: Optional[Dict[str, List[float]]] = None,
    ):
        from manic.io.compound_reader import read_compound_with_session
        from manic.validation.unlabelled_identity import (
            IdentityAssessmentSet,
            IdentitySampleAssessment,
            qualifier_pair,
        )

        compound = read_compound_with_session(compound_name, None)
        if not compound.is_unlabelled_target:
            raise ValueError(
                f"{compound_name!r} does not have quantifier/qualifier channels"
            )
        channels = tuple(compound.analysis_channels)

        if eics_by_sample is not None:
            by_sample: dict = {}
            for sample_name in sample_names:
                eic = eics_by_sample.get(sample_name)
                if eic is None:
                    by_sample[sample_name] = LookupError(
                        f"EIC not found for {compound_name} in {sample_name}"
                    )
                    continue
                try:
                    sample_compound = read_compound_with_session(
                        compound_name, sample_name
                    )
                    sample_areas = (
                        areas_by_sample.get(sample_name)
                        if areas_by_sample is not None
                        else None
                    )
                    by_sample[sample_name] = self._assess_identity(
                        sample_name, sample_compound, eic, areas=sample_areas
                    )
                except Exception as exc:
                    by_sample[sample_name] = exc
        else:
            by_sample = self.assess_unlabelled_identity_by_sample(
                compound_name, sample_names
            )

        samples = []
        for sample_name in sample_names:
            outcome = by_sample[sample_name]
            if isinstance(outcome, Exception):
                samples.append(
                    IdentitySampleAssessment(
                        sample_name=sample_name,
                        qc=None,
                        qualifiers=qualifier_pair(channels, None, error=str(outcome)),
                        error=str(outcome),
                    )
                )
                continue
            samples.append(
                IdentitySampleAssessment(
                    sample_name=sample_name,
                    qc=outcome,
                    qualifiers=qualifier_pair(channels, outcome),
                )
            )
        return IdentityAssessmentSet(compound_name, channels, tuple(samples))

    def _get_corrector(self) -> NaturalAbundanceCorrector:
        corrector = getattr(self._corrector_local, "corrector", None)
        if corrector is None:
            corrector = NaturalAbundanceCorrector()
            self._corrector_local.corrector = corrector
        return corrector

    def _correct_areas(self, areas: np.ndarray, row) -> np.ndarray:
        return self._get_corrector().correct_areas(
            areas,
            row["formula"],
            row["label_type"],
            row["label_atoms"] or 0,
            row["tbdms"] or 0,
            row["meox"] or 0,
            row["me"] or 0,
        )

    def _calculate_raw_and_corrected_areas_from_raw_component(
        self,
        time_data: np.ndarray,
        raw_intensity_data: np.ndarray,
        row,
        *,
        use_legacy: bool,
        baseline_correction: bool,
    ) -> tuple[List[float], List[float]]:
        """Integrate the raw traces once, then correct the raw area vector."""
        label_atoms = row["label_atoms"] or 0
        deconvolve = chromatographic_peak_deconvolution_enabled(
            row["deconvolution_level"]
        )
        if label_atoms <= 0 or not row["formula"] or not deconvolve:
            raw_areas = calculate_peak_areas(
                time_data,
                raw_intensity_data,
                label_atoms,
                row["retention_time"],
                row["loffset"],
                row["roffset"],
                channel_count=_row_channel_count(row),
                use_legacy=use_legacy,
                baseline_correction=baseline_correction,
                chromatographic_peak_deconvolution_stringency=row["deconvolution_level"],
                chromatographic_peak_deconvolution_fit_type=row["deconvolution_fit_type"],
                chromatographic_peak_deconvolution_noise_gate=row["deconvolution_noise_gate"],
            )
            if label_atoms > 0:
                # No formula fails here too: raw areas must never pass as corrected.
                return raw_areas, self._corrected_or_empty(raw_areas, row)
            # Return a distinct corrected list so downstream consumers can never
            # mutate raw and corrected areas through the same object.
            return raw_areas, list(raw_areas)

        n_time_points = len(time_data)
        num_isotopologues = label_atoms + 1
        if raw_intensity_data.size != num_isotopologues * n_time_points:
            return [], []

        raw_matrix = raw_intensity_data.reshape(num_isotopologues, n_time_points)
        bundle = deconvolve_channel_matrix(
            time_data,
            raw_matrix,
            retention_time=row["retention_time"],
            loffset=row["loffset"],
            roffset=row["roffset"],
            stringency=row["deconvolution_level"],
            fit_type=row["deconvolution_fit_type"],
            noise_gate=row["deconvolution_noise_gate"],
        )
        return self._areas_from_deconvolved(
            time_data,
            bundle,
            row,
            raw_matrix,
            use_legacy=use_legacy,
            baseline_correction=baseline_correction,
        )

    def _areas_from_deconvolved(
        self,
        time_data: np.ndarray,
        bundle,
        row,
        raw_intensity: np.ndarray,
        *,
        use_legacy: bool,
        baseline_correction: bool,
    ) -> tuple[List[float], List[float]]:
        raw_areas = integrate_bundle_areas(
            time_data,
            bundle,
            raw_intensity,
            baseline_correction=baseline_correction,
            use_legacy=use_legacy,
            retention_time=row["retention_time"],
            loffset=row["loffset"],
            roffset=row["roffset"],
            label_atoms=row["label_atoms"] or 0,
            channel_count=_row_channel_count(row),
        )
        return raw_areas, self._corrected_or_empty(raw_areas, row)

    def _corrected_or_empty(self, raw_areas: List[float], row) -> List[float]:
        try:
            return [float(a) for a in self._correct_areas(raw_areas, row)]
        except NaturalAbundanceCorrectionError as exc:
            logger.warning(
                "No corrected areas for %s in %s: %s",
                row["compound_name"],
                row["sample_name"],
                exc,
            )
            return []

    def _compute_compound_areas(
        self, sample_name: str, compound_name: str
    ) -> List[float]:
        with get_connection() as conn:
            meta = conn.execute(
                "SELECT ? AS sample_name, c.compound_name, c.label_atoms, "
                "COALESCE(NULLIF((SELECT COUNT(*) FROM compound_ions ci "
                "WHERE ci.compound_name = c.compound_name), 0), c.label_atoms + 1) AS channel_count, "
                "COALESCE(sa.retention_time, c.retention_time) as retention_time, "
                "COALESCE(sa.loffset, c.loffset) as loffset, "
                "COALESCE(sa.roffset, c.roffset) as roffset, "
                "c.baseline_correction, c.deconvolution_level, "
                "COALESCE(sft.fit_type, c.deconvolution_fit_type) AS deconvolution_fit_type, "
                "c.deconvolution_noise_gate, "
                "c.formula, c.label_type, c.tbdms, c.meox, c.me "
                "FROM compounds c "
                "LEFT JOIN session_activity sa "
                "  ON sa.compound_name = c.compound_name "
                "  AND sa.sample_name = ? AND sa.sample_deleted = 0 "
                "LEFT JOIN sample_fit_type sft "
                "  ON sft.compound_name = c.compound_name AND sft.sample_name = ? "
                "WHERE c.compound_name = ? AND c.deleted = 0",
                (sample_name, sample_name, sample_name, compound_name),
            ).fetchone()
            if meta is None:
                return []

            row = conn.execute(
                "SELECT x_axis, y_axis as y FROM eic "
                "WHERE sample_name = ? AND compound_name = ? AND deleted = 0",
                (sample_name, compound_name),
            ).fetchone()
            if row is None:
                return []

            time_data = np.frombuffer(zlib.decompress(row["x_axis"]), dtype=np.float64)
            intensity_data = np.frombuffer(
                zlib.decompress(row["y"]), dtype=np.float64
            )
            baseline_flag = (
                bool(meta["baseline_correction"])
                if meta["baseline_correction"]
                else False
            )
            _, areas = self._calculate_raw_and_corrected_areas_from_raw_component(
                time_data,
                intensity_data,
                meta,
                use_legacy=self.use_legacy_integration,
                baseline_correction=baseline_flag,
            )
            return areas

    def validate_peak_area(
        self,
        sample_name: str,
        compound_name: str,
        internal_standard: str,
        min_ratio: float,
        internal_standard_isotope_index: int = 0,
    ) -> bool:
        """
        Validate if a compound's total peak area meets the minimum threshold.
        
        The validation compares the compound's total area (sum of all isotopologues)
        against a threshold calculated as: internal_standard_reference_peak × min_ratio.
        
        This ensures peaks are large enough relative to the internal standard to be
        considered reliable for quantification.
        
        Args:
            sample_name: Name of the sample
            compound_name: Name of the compound to validate
            internal_standard: Name of the internal standard compound
            min_ratio: Minimum ratio threshold (e.g., 0.05 for 5%)
            
        Returns:
            True if compound total area >= (internal standard reference peak × min_ratio)
            True if validation is disabled (min_ratio <= 0 or no internal standard)
            False if the reference peak has no signal (the sample cannot be quantified)
            False otherwise (compound fails validation)
            
        Example:
            Compound total = 17.5, IS M0 = 200.0, ratio = 0.05
            Threshold = 200.0 × 0.05 = 10.0
            17.5 >= 10.0 → Returns True (valid)
        """
        if min_ratio <= 0 or not internal_standard:
            return True

        # Compute only the two compounds we actually need (the validated compound
        # and the internal standard) rather than deconvolving the whole dataset.
        # Unlabelled quantification is defined by the Q ion alone. Summing qualifier-ion
        # areas here could let a weak/absent Q ion pass validation merely because
        # an interfering qualifier channel is intense.
        compound_total = self.get_compound_total_area(sample_name, compound_name)

        idx = internal_standard_isotope_index
        is_areas = self.get_compound_areas(sample_name, internal_standard)
        is_ref = (
            float(is_areas[idx]) if is_areas and 0 <= idx < len(is_areas) else 0.0
        )

        if is_ref <= 0:
            return False

        threshold = is_ref * min_ratio
        return compound_total >= threshold

    def peak_verdict(
        self,
        sample_name: str,
        compound_name: str,
        internal_standard: str,
        min_ratio: float,
        internal_standard_isotope_index: int = 0,
        reviews: Dict[tuple[str, str], PeakReview] | None = None,
    ) -> PeakVerdict:
        meets_threshold = self.validate_peak_area(
            sample_name,
            compound_name,
            internal_standard,
            min_ratio,
            internal_standard_isotope_index=internal_standard_isotope_index,
        )
        review = None if reviews is None else reviews.get((compound_name, sample_name))
        return resolve_verdict(meets_threshold, review)

    def get_sample_peak_metrics(
        self,
        sample_name: str,
        internal_standard: str,
        internal_standard_isotope_index: int = 0,
    ) -> Dict[str, Dict[str, float]]:
        """
        Get quantification-response metrics for all compounds in a sample.
        
        Returns a dictionary mapping each compound to its total area and the
        internal standard's reference peak area. Useful for batch validation or export.
        
        Args:
            sample_name: Name of the sample
            internal_standard: Name of the internal standard compound
            
        Returns:
            Dictionary of {compound_name: {"compound_total": float, "internal_standard_reference": float}}

        Example:
            {
                "Pyruvate": {"compound_total": 175.0, "internal_standard_reference": 550.0},
                "Lactate": {"compound_total": 125.0, "internal_standard_reference": 550.0}
            }
        """
        sample_data = self.get_sample_corrected_data(sample_name)
        is_ref = self.get_compound_isotope_area(
            sample_name, internal_standard, internal_standard_isotope_index
        )

        metrics = {}
        for compound_name, areas in sample_data.items():
            compound_total = self.get_compound_total_area(sample_name, compound_name)
            metrics[compound_name] = {
                "compound_total": compound_total,
                "internal_standard_reference": is_ref,
            }
        
        return metrics

    def get_background_ratios(self, compounds: List[dict]) -> Dict[str, float]:
        from manic.processors.calibration import calculate_background_ratios
        cache_key = f"bg_ratios_{len(compounds)}_{self.use_legacy_integration}"
        if cache_key in self._background_ratios_cache:
            logger.debug("Using cached background ratios")
            return self._background_ratios_cache[cache_key]
        values = calculate_background_ratios(self, compounds)
        self._background_ratios_cache[cache_key] = values
        return values

    def get_mrrf_values(
        self,
        compounds: List[dict],
        internal_standard_compound: str,
        internal_standard_isotope_index: int = 0,
        assumed: Optional[set] = None,
    ) -> Dict[str, float]:
        from manic.processors.calibration import calculate_mrrf_values

        cache_key = (
            f"mrrf_{len(compounds)}_{internal_standard_compound}_"
            f"{internal_standard_isotope_index}_{self.use_legacy_integration}"
        )
        if cache_key in self._mrrf_cache:
            logger.debug("Using cached MRRF values")
            if assumed is not None:
                assumed.update(self._mrrf_assumed_cache.get(cache_key, set()))
            return self._mrrf_cache[cache_key]
        assumed_set: set = set()
        values = calculate_mrrf_values(
            self,
            compounds,
            internal_standard_compound,
            internal_standard_isotope_index=internal_standard_isotope_index,
            assumed=assumed_set,
        )
        self._mrrf_cache[cache_key] = values
        self._mrrf_assumed_cache[cache_key] = assumed_set
        if assumed is not None:
            assumed.update(assumed_set)
        return values

