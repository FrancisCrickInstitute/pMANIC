"""Run a render's missing curve fits on worker processes before the GUI needs them.

A render first runs with the fit caches in probe mode, which records the key of
every fit it would compute and skips it. The missing fits run in parallel on a
pool of spawn workers from the first sample on, and the results seed the caches,
so the real render reads every fit from memory. Workers run the same fit function on the same
bytes, so the fitted models are identical to computing them in the GUI thread.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import BrokenExecutor, CancelledError, Future, ProcessPoolExecutor
from multiprocessing import get_context, parent_process

from manic.io.compound_reader import read_compounds_with_session
from manic.processors import chromatographic_peak_deconvolution as deconv
from manic.processors.display_deconvolution import PlotDisplay, plot_display
from manic.processors.eic_processing import get_eics_for_compound

logger = logging.getLogger(__name__)

_FITS = {
    fit.__name__: fit
    for fit in (deconv._fit_single_from_bytes, deconv._fit_joint_from_bytes)
}
_CACHED_FITS = {
    deconv._fit_single_from_bytes.__name__: deconv._fit_single_component_model_cached,
    deconv._fit_joint_from_bytes.__name__: deconv._fit_joint_component_model_cached,
}
_pool: ProcessPoolExecutor | None = None
_pool_lock = threading.Lock()
_bg_lock = threading.Lock()
_bg_futures: dict[tuple, Future] = {}
_bg_compound: str | None = None  # the compound the queued look-ahead fits belong to
FITS_PER_TASK = 6


def _compute(key: tuple, context: tuple | None = None) -> tuple[bool, object]:
    name, *args = key
    deconv._local_fit_context.entry = context  # The seeds the probe found, not found again.
    try:
        return True, _FITS[name](*args)
    except Exception:
        # The GUI thread repeats this fit, so it raises and handles it as before.
        return False, None
    finally:
        deconv._local_fit_context.entry = None


def _compute_batch(fits: tuple[tuple, ...]) -> list[tuple[bool, object]]:
    return [_compute(key, context) for key, context in fits]


def _noop() -> None:
    return None


def _start_worker() -> None:
    """Runs in each worker: a crashed or force-quit app must not leave its workers behind."""

    def wait() -> None:
        parent_process().join()
        os._exit(0)

    threading.Thread(target=wait, daemon=True).start()
    # The fit code imports SciPy on first use, which the first plot would wait for.
    from scipy import optimize, signal, special  # noqa: F401


def pool_worker_count() -> int:
    # A container or a job scheduler may allow fewer cores than the machine has.
    if hasattr(os, "sched_getaffinity"):
        return min(len(os.sched_getaffinity(0)), 8)
    return min(os.cpu_count() or 1, 8)


def start_pool() -> ProcessPoolExecutor:
    """Start the workers early so their imports overlap with other work."""
    global _pool
    with _pool_lock:
        if _pool is None:
            workers = pool_worker_count()
            _pool = ProcessPoolExecutor(
                max_workers=workers,
                mp_context=get_context("spawn"),
                initializer=_start_worker,
            )
            for _ in range(workers):
                _pool.submit(_noop)
        return _pool


def reset_pool(broken_pool: ProcessPoolExecutor) -> None:
    """Drop and shut down a broken shared pool so the next caller starts a fresh one."""
    global _pool
    with _pool_lock:
        if _pool is broken_pool:
            _pool = None
    try:
        broken_pool.shutdown(wait=False, cancel_futures=True)
    except Exception:
        pass


def _seed_lru_from_result(key: tuple, ok: bool, fitted: object) -> None:
    if not ok:
        return
    name, *args = key
    cached_fn = _CACHED_FITS.get(name)
    if cached_fn is None:
        return
    deconv._local_prefetched.entry = (key, fitted)
    try:
        cached_fn(*args)
    finally:
        deconv._local_prefetched.entry = None


def _on_bg_done(key: tuple, future: Future) -> None:
    try:
        if not future.cancelled():
            ok, fitted = future.result()
            _seed_lru_from_result(key, ok, fitted)
    except Exception:
        pass
    finally:
        with _bg_lock:
            if _bg_futures.get(key) is future:
                _bg_futures.pop(key, None)


def cancel_background_prefetch(keep_keys: set[tuple] | None = None) -> None:
    """Cancel pending look-ahead fits not needed by ``keep_keys``."""
    with _bg_lock:
        to_cancel = [
            (key, future)
            for key, future in _bg_futures.items()
            if keep_keys is None or key not in keep_keys
        ]
    # Call future.cancel() outside _bg_lock: cancelling invokes done callbacks
    # synchronously on this thread, and _on_bg_done acquires _bg_lock.
    for key, future in to_cancel:
        if future.cancel():
            with _bg_lock:
                if _bg_futures.get(key) is future:
                    _bg_futures.pop(key, None)


def _probe(render: Callable[[], object]) -> tuple[object, dict[tuple, tuple | None]]:
    """What ``render`` returns with the fits cached so far, and the keys of those it lacks,
    each with its seeds."""
    keys = deconv._probe.keys = {}
    try:
        return render(), keys
    except Exception:
        # Only a speed-up: the real render meets the same error and reports it.
        return None, {}
    finally:
        deconv._probe.keys = None


def stream_displays(eics, compounds, *, use_corrected: bool) -> Iterator[PlotDisplay]:
    """Yield each sample's display in order, while the workers fit the samples after it."""

    def display(eic, compound) -> PlotDisplay:
        return plot_display(eic.time, eic.intensity, compound, use_corrected=use_corrected)

    pairs = list(zip(eics, compounds))
    if pairs and _bg_compound != pairs[0][0].compound_name:
        cancel_background_prefetch()
    running: dict[tuple, tuple[Future, int | None]] = {}
    waiting: dict[tuple, tuple | None] = {}
    pool = None

    def submit() -> None:
        nonlocal pool
        try:
            pool = start_pool()
            batch = pool.submit(_compute_batch, tuple(waiting.items()))
        except Exception as error:
            batch = Future()
            batch.set_exception(error)
        running.update((key, (batch, index)) for index, key in enumerate(waiting))
        waiting.clear()

    def drop_queued() -> None:
        for future, index in running.values():
            if index is not None:
                future.cancel()
        running.clear()

    probed = []
    for eic, compound in pairs:
        shown, missing = _probe(lambda: display(eic, compound))
        probed.append((shown, missing))
        for key in missing:
            if key in running or key in waiting:
                continue
            with _bg_lock:
                queued = _bg_futures.get(key)
            if queued is not None and not queued.cancelled():
                running[key] = (queued, None)
                continue
            waiting[key] = missing[key]
            if len(waiting) == FITS_PER_TASK:
                submit()
    cancel_background_prefetch(keep_keys=set(running))
    # One fit alone is not worth a trip to a worker; its display computes it.
    if len(waiting) > 1 or (waiting and running):
        submit()

    try:
        for (eic, compound), (shown, missing) in zip(pairs, probed):
            for key in missing:
                if key not in running:
                    continue
                # Once, even when samples share a fit: the first display caches it.
                future, index = running.pop(key)
                try:
                    result = future.result()
                except CancelledError:
                    continue  # An export cancels the look-ahead; the display fits it.
                except Exception as error:
                    # The displays compute the fits themselves, so this only costs time.
                    logger.warning("Parallel fits failed; fitting in-process", exc_info=True)
                    broken = pool or _pool  # Every fit may be a look-ahead one.
                    if isinstance(error, BrokenExecutor) and broken is not None:
                        reset_pool(broken)
                    drop_queued()
                    break
                ok, fitted = result if index is None else result[index]
                if ok:
                    with deconv._prefetched_lock:
                        deconv._prefetched[key] = fitted
            yield display(eic, compound) if missing or shown is None else shown
    finally:
        # A plot that failed partway must not leave its fits queued ahead of the next.
        drop_queued()


def prefetch_display_fits_async(
    compound_name: str,
    samples: list[str],
    *,
    use_corrected: bool,
) -> None:
    """Queue missing fits for an upcoming compound on the shared worker pool."""
    if not compound_name or not samples:
        return
    try:
        eics = get_eics_for_compound(compound_name, samples)
        compounds_by_sample = read_compounds_with_session(
            compound_name, [eic.sample_name for eic in eics]
        )
        pairs = [
            (eic, compounds_by_sample[eic.sample_name])
            for eic in eics
            if eic.sample_name in compounds_by_sample
        ]
    except Exception:
        return
    _shown, missing = _probe(
        lambda: [
            plot_display(eic.time, eic.intensity, compound, use_corrected=use_corrected)
            for eic, compound in pairs
        ]
    )
    if len(missing) < 2:
        return
    global _bg_compound
    _bg_compound = compound_name
    pool = None
    submitted: list[tuple[tuple, Future]] = []
    try:
        pool = start_pool()
        with _bg_lock:
            for key in missing:
                if key in _bg_futures:
                    continue
                fut = pool.submit(_compute, key, missing[key])
                _bg_futures[key] = fut
                submitted.append((key, fut))
    except Exception:
        logger.debug("Background look-ahead fit prefetch failed", exc_info=True)
        if pool is not None:
            reset_pool(pool)
    finally:
        # Attach callbacks outside _bg_lock even after a partial submit failure
        # so completed futures always leave _bg_futures.
        for key, fut in submitted:
            fut.add_done_callback(lambda f, k=key: _on_bg_done(k, f))


def discard_prefetched() -> None:
    with deconv._prefetched_lock:
        deconv._prefetched.clear()
