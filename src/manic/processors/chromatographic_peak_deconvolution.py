from __future__ import annotations

import dataclasses
import functools
import math
import threading
import warnings
from dataclasses import dataclass
from typing import Literal

import numpy as np

from manic.constants import DEFAULT_RT_WINDOW, DEFAULT_RT_WINDOW_BUFFER
from manic.processors import rust_fitter


def _imported_on_first_call(module: str, name: str):
    # SciPy takes ~0.4 s to import, which the window does not need to open.
    def load(*args, **kwargs):
        # A plain import statement, so PyInstaller still bundles these modules.
        from scipy import optimize, signal, special

        modules = {"optimize": optimize, "signal": signal, "special": special}
        function = getattr(modules[module], name)
        if globals()[name] is load:  # a test may have patched the name since
            globals()[name] = function
        return function(*args, **kwargs)

    return load


least_squares = _imported_on_first_call("optimize", "least_squares")
nnls = _imported_on_first_call("optimize", "nnls")
find_peaks = _imported_on_first_call("signal", "find_peaks")
peak_widths = _imported_on_first_call("signal", "peak_widths")
erfc = _imported_on_first_call("special", "erfc")
erfcx = _imported_on_first_call("special", "erfcx")

ChromatographicPeakDeconvolutionStringency = Literal[
    "off",
    "1",
    "2",
    "3",
    "4",
    "5",
    "6",
    "7",
    "low",
    "medium",
    "high",
]
PeakShapeModel = Literal["gaussian", "bi_gaussian", "emg"]
PeakShapeFitType = Literal["auto", "gaussian", "bi_gaussian", "emg"]
PEAK_SHAPE_FIT_TYPES: tuple[PeakShapeFitType, ...] = (
    "auto",
    "gaussian",
    "bi_gaussian",
    "emg",
)
DEFAULT_DECONVOLUTION_LEVEL = "4"
DEFAULT_DECONVOLUTION_FIT_TYPE = "auto"
MIN_DECONVOLUTION_CONTEXT_MINUTES = DEFAULT_RT_WINDOW


@dataclass(frozen=True)
class ChromatographicPeakDeconvolutionParameters:
    smooth_points: int
    min_prominence_fraction: float
    min_height_fraction: float
    min_width_points: float
    max_components: int
    bic_improvement: float
    min_component_fraction: float
    shape_models: tuple[PeakShapeModel, ...]
    max_nfev: int
    # Curvature-prominence threshold (fraction of the trace's curvature range)
    # for detecting *shoulders* - overlapping components that ride on a flank
    # without forming their own local maximum. 0.0 disables shoulder detection;
    # smaller positive values are more sensitive. Only the higher levels enable
    # it, so the conservative levels keep their summit-only behaviour.
    shoulder_curvature_fraction: float = 0.0


@dataclass(frozen=True)
class ComponentWindow:
    left: int
    apex: int
    right: int


@dataclass(frozen=True)
class FittedComponentModel:
    baseline: np.ndarray
    components: np.ndarray
    centers: np.ndarray
    bic: float
    rss: float
    shape_model: PeakShapeModel
    # Continuous-model parameters, so the fitted curve can be re-evaluated on any
    # time grid (rather than only at the acquisition scan points). Centers are in
    # window-relative coordinates (add x0 to get absolute time); norms hold the
    # per-component normalization (max of the raw shape over the fit window).
    shape_params: np.ndarray | None = None
    norms: np.ndarray | None = None
    weights: np.ndarray | None = None
    intercept: np.ndarray | None = None
    x0: float = 0.0


@dataclass(frozen=True)
class DeconvolutionModel:
    """The continuous fitted model, evaluable on any time grid.

    This lets both display and integration use the exact same smooth curve the
    optimiser found, instead of its values sampled at the acquisition scans.
    """

    x0: float
    shape_model: PeakShapeModel
    shape_params: np.ndarray  # (n_components, n_shape_params), centers in x_rel
    norms: np.ndarray  # (n_components,)
    intercept: np.ndarray  # (n_channels,) >= 0
    weights: np.ndarray  # (n_channels, n_components) >= 0
    selected_index: int
    fit_left: float
    fit_right: float
    integration_left: float
    integration_right: float
    was_1d: bool = False

    @property
    def n_components(self) -> int:
        return int(self.shape_params.shape[0])

    def evaluate(self, time_grid: np.ndarray, component_index: int) -> np.ndarray:
        """Return baseline + component on ``time_grid`` for every channel.

        Shape is (n_channels, len(grid)), or (len(grid),) for 1-D inputs.
        """
        grid = np.asarray(time_grid, dtype=np.float64)
        raw = _raw_component_shapes(
            grid - self.x0, self.shape_model, self.shape_params[component_index][None, :]
        )[0]
        norm = float(self.norms[component_index])
        unit = raw / norm if norm > 0 and np.isfinite(norm) else np.zeros_like(raw)
        component = self.weights[:, component_index][:, None] * unit[None, :]
        out = np.maximum(self.intercept[:, None] + component, 0.0)
        return out[0] if self.was_1d else out

    def evaluate_selected(self, time_grid: np.ndarray) -> np.ndarray:
        return self.evaluate(time_grid, self.selected_index)


@dataclass(frozen=True)
class EICChromatographicPeakDeconvolutionResult:
    selected: np.ndarray
    selected_mask: np.ndarray
    excluded: list[np.ndarray]
    excluded_masks: list[np.ndarray]
    selected_center: float | None
    component_centers: list[float]
    model: DeconvolutionModel | None = None
    empty: bool = False


@dataclass(frozen=True)
class ChannelDeconvolution:
    index: int
    result: EICChromatographicPeakDeconvolutionResult


@dataclass(frozen=True)
class ChannelDeconvolutionBundle:
    time: np.ndarray
    channels: tuple[ChannelDeconvolution, ...]

    def scan_stack(self, intensity: np.ndarray) -> np.ndarray:
        matrix, _ = _as_trace_matrix(
            np.asarray(intensity, dtype=np.float64)
        )
        if matrix.shape != (len(self.channels), len(self.time)):
            raise ValueError(
                "Intensity shape does not match the deconvolution bundle. "
                f"Expected {(len(self.channels), len(self.time))}, got {matrix.shape}."
            )
        scans = matrix.copy()
        for channel in self.channels:
            if channel.result.empty:
                scans[channel.index] = 0.0
        return scans

    def selected_scan_stack(self) -> np.ndarray:
        if not self.channels:
            return np.empty((0, len(self.time)), dtype=np.float64)
        return self.scan_stack(
            np.vstack(
                [
                    np.asarray(
                        channel.result.selected, dtype=np.float64
                    ).reshape(-1)
                    for channel in self.channels
                ]
            )
        )

    def uses_model_areas(self) -> bool:
        active = tuple(
            channel for channel in self.channels if not channel.result.empty
        )
        return bool(active) and all(
            channel.result.model is not None for channel in active
        )

    def has_any_model(self) -> bool:
        return any(channel.result.model is not None for channel in self.channels)

    def shows_model_overlays(self, *, independent_channels: bool) -> bool:
        if independent_channels:
            return self.has_any_model()
        return self.uses_model_areas()

    def evaluate_selected_stack(self, grid: np.ndarray) -> np.ndarray:
        """Evaluate every channel's selected component on a shared time grid."""
        grid = np.asarray(grid, dtype=np.float64)
        time = np.asarray(self.time, dtype=np.float64)
        rows: list[np.ndarray] = []
        for channel in self.channels:
            if channel.result.empty:
                rows.append(np.zeros(grid.size, dtype=np.float64))
                continue
            model = channel.result.model
            if model is not None:
                values = np.asarray(model.evaluate_selected(grid), dtype=np.float64)
                rows.append(np.ravel(values))
                continue
            selected = np.asarray(channel.result.selected, dtype=np.float64).reshape(-1)
            mask = np.asarray(channel.result.selected_mask, dtype=bool).reshape(-1)
            sampled = np.zeros(time.size, dtype=np.float64)
            sampled[mask] = selected[mask]
            rows.append(np.interp(grid, time, sampled, left=0.0, right=0.0))
        if not rows:
            return np.zeros((0, grid.size), dtype=np.float64)
        return np.vstack(rows)


# The ladder is recentred so the default level "4" is as *selective* (aggressive
# at splitting overlaps) as the old level "6", while keeping a modest compute
# budget at the low/mid levels. Selectivity is driven by the detection fields
# (smooth_points, min_prominence_fraction, min_height_fraction, min_width_points,
# bic_improvement, min_component_fraction); cost is driven by max_components,
# shape_models (EMG is the expensive one) and max_nfev. Raising selectivity
# without inflating the cost fields keeps export and interactive browsing fast
# even though the default now resolves weaker shoulders. Levels 5-7 push beyond
# the old top end (more components, EMG, larger optimizer budget).
STRINGENCY_PRESETS: dict[str, ChromatographicPeakDeconvolutionParameters] = {
    "1": ChromatographicPeakDeconvolutionParameters(
        13, 0.20, 0.10, 6.0, 2, 12.0, 0.030, ("gaussian",), 160, 0.0
    ),
    "2": ChromatographicPeakDeconvolutionParameters(
        9, 0.12, 0.07, 4.5, 2, 8.0, 0.020, ("gaussian", "bi_gaussian"), 200, 0.0
    ),
    "3": ChromatographicPeakDeconvolutionParameters(
        5, 0.06, 0.05, 3.0, 3, 4.0, 0.012, ("gaussian", "bi_gaussian"), 240, 0.0
    ),
    "4": ChromatographicPeakDeconvolutionParameters(
        3, 0.03, 0.03, 2.0, 3, 2.0, 0.0075, ("gaussian", "bi_gaussian"), 280, 0.0
    ),
    "5": ChromatographicPeakDeconvolutionParameters(
        3, 0.02, 0.025, 1.8, 4, 1.0, 0.006, ("gaussian", "bi_gaussian", "emg"), 340, 0.30
    ),
    "6": ChromatographicPeakDeconvolutionParameters(
        1, 0.015, 0.02, 1.5, 4, 0.5, 0.005, ("gaussian", "bi_gaussian", "emg"), 400, 0.20
    ),
    "7": ChromatographicPeakDeconvolutionParameters(
        1, 0.01, 0.015, 1.2, 5, 0.0, 0.004, ("gaussian", "bi_gaussian", "emg"), 460, 0.12
    ),
}
STRINGENCY_ALIASES = {"low": "2", "medium": "4", "high": "6"}

# Noise-gate presets: each maps a user-facing preset name to the minimum
# "smoothness" (lag-1 autocorrelation of the trace's first differences) a window
# must reach to be worth deconvolving. A smooth peak - even if sparsely sampled
# or weak - produces consecutive same-sign slopes (a positive value), while
# white noise alternates sign (about -0.5). Windows below the chosen threshold
# are treated as "too messy": the (expensive and usually discarded) curve fit is
# skipped and the raw trace is used, both for export integration and the
# on-screen overlay. ``None`` ("off") disables the smoothness gate entirely.
#   - balanced (default): sits in the empty gap between noise (~-0.5) and real
#     peaks (>=+0.3), biased slightly toward keeping borderline peaks.
#   - lenient: only skips near-pure noise.
#   - aggressive: only fits clearly smooth peaks.
NOISE_GATE_PRESETS: dict[str, float | None] = {
    "off": None,
    "lenient": -0.3,
    "balanced": -0.1,
    "aggressive": 0.1,
}
NOISE_GATE_TYPES: tuple[str, ...] = tuple(NOISE_GATE_PRESETS)
DEFAULT_NOISE_GATE = "balanced"

# Maximum relative residual (sum of squares of recon-minus-raw over sum of
# squares of raw) for a joint fit to be trusted over the raw trace. Above this
# the model reproduces the data poorly and we fall back to raw integration.
FIT_QUALITY_MAX_REL_RESIDUAL = 0.15


def _trace_is_empty(row: np.ndarray) -> bool:
    if row.size == 0:
        return True
    finite = np.asarray(row, dtype=np.float64)
    finite = finite[np.isfinite(finite)]
    return finite.size == 0 or float(np.max(finite)) <= 0.0


def normalize_noise_gate(value: str | None) -> str:
    value = (value or DEFAULT_NOISE_GATE).lower().strip()
    return value if value in NOISE_GATE_PRESETS else DEFAULT_NOISE_GATE


def normalize_stringency(value: str | None) -> str:
    value = (value or "off").lower().strip()
    value = STRINGENCY_ALIASES.get(value, value)
    return value if value == "off" or value in STRINGENCY_PRESETS else "off"


def chromatographic_peak_deconvolution_enabled(value: str | None) -> bool:
    return normalize_stringency(value) != "off"


def normalize_fit_type(value: str | None) -> PeakShapeFitType:
    value = (value or "auto").lower().strip()
    return value if value in PEAK_SHAPE_FIT_TYPES else "auto"


def deconvolve_channel_matrix(
    time_data: np.ndarray,
    intensity_data: np.ndarray,
    *,
    retention_time: float | None,
    loffset: float | None = None,
    roffset: float | None = None,
    stringency: str | None = "off",
    fit_type: str | None = "auto",
    noise_gate: str | None = DEFAULT_NOISE_GATE,
) -> ChannelDeconvolutionBundle:
    time = np.asarray(time_data, dtype=np.float64)
    intensity = np.asarray(intensity_data, dtype=np.float64)
    matrix, _ = _as_trace_matrix(intensity)
    channels = []
    for index in range(matrix.shape[0]):
        result = deconvolve_eic(
            time,
            matrix[index],
            retention_time=retention_time,
            loffset=loffset,
            roffset=roffset,
            stringency=stringency,
            fit_type=fit_type,
            noise_gate=noise_gate,
        )
        integration_mask = np.asarray(
            result.selected_mask, dtype=bool
        ).reshape(-1)
        if result.model is None and _trace_is_empty(
            matrix[index, integration_mask]
        ):
            result = dataclasses.replace(result, empty=True)
        channels.append(ChannelDeconvolution(index=index, result=result))
    return ChannelDeconvolutionBundle(time=time, channels=tuple(channels))


def deconvolve_eic(
    time_data: np.ndarray,
    intensity_data: np.ndarray,
    *,
    retention_time: float | None,
    loffset: float | None = None,
    roffset: float | None = None,
    stringency: str | None = "off",
    fit_type: str | None = "auto",
    noise_gate: str | None = DEFAULT_NOISE_GATE,
) -> EICChromatographicPeakDeconvolutionResult:
    """Split one EIC into components and keep the one nearest RT.

    Clean peaks become a one-component model. Overlaps are split. Messy,
    empty, failed, or collapsed-overlap fits fall back to the raw trace.
    Multi-channel matrices go through ``deconvolve_channel_matrix``.
    """
    mode = normalize_stringency(stringency)
    shape_fit_type = normalize_fit_type(fit_type)
    min_smoothness = NOISE_GATE_PRESETS[normalize_noise_gate(noise_gate)]
    time = np.asarray(time_data, dtype=np.float64)
    intensity = np.asarray(intensity_data, dtype=np.float64)
    matrix, was_1d = _as_trace_matrix(intensity)
    if matrix.shape[0] > 1:
        raise ValueError(
            "deconvolve_eic fits one chromatographic channel. "
            "Use deconvolve_channel_matrix for multi-channel matrices."
        )

    if mode == "off" or time.size < 3 or intensity.size == 0:
        return _unchanged_result(time, intensity)

    params = STRINGENCY_PRESETS[mode]
    if shape_fit_type != "auto":
        params = dataclasses.replace(params, shape_models=(shape_fit_type,))

    if matrix.shape[1] != time.size:
        return _unchanged_result(time, intensity)

    integration_mask = _window_mask(time, retention_time, loffset, roffset)
    if np.count_nonzero(integration_mask) == 0:
        return _masked_result(time, intensity, integration_mask)

    fit_mask = _deconvolution_fit_mask(time, retention_time, loffset, roffset)
    fit_mask = fit_mask | integration_mask
    if np.count_nonzero(fit_mask) < 5:
        return _masked_result(time, intensity, integration_mask)

    nominal_bounds = (
        (
            float(retention_time - loffset),
            float(retention_time + roffset),
        )
        if retention_time is not None
        and loffset is not None
        and roffset is not None
        else None
    )
    selected, selected_mask, excluded, excluded_masks, centers, model = (
        _deconvolve_matrix(
            time,
            matrix,
            fit_mask,
            integration_mask,
            retention_time,
            params,
            min_smoothness,
            nominal_bounds,
        )
    )
    if model is not None and was_1d:
        model = dataclasses.replace(model, was_1d=True)

    target_rt = (
        retention_time
        if retention_time is not None
        else float(time[np.argmax(np.sum(matrix, axis=0))])
    )
    no_in_window_peak = model is None and bool(centers)
    if model is not None:
        selected_center = float(
            model.x0 + model.shape_params[model.selected_index, 0]
        )
    elif no_in_window_peak:
        selected_center = None
    else:
        selected_center = float(target_rt)
    return EICChromatographicPeakDeconvolutionResult(
        selected=_restore_shape(selected, was_1d),
        selected_mask=_restore_shape(selected_mask, was_1d),
        excluded=[_restore_shape(component, was_1d) for component in excluded],
        excluded_masks=[
            _restore_shape(component, was_1d) for component in excluded_masks
        ],
        selected_center=selected_center,
        component_centers=sorted(set(centers)) if centers else [selected_center],
        model=model,
        empty=no_in_window_peak,
    )


def _deconvolve_matrix(
    time: np.ndarray,
    matrix: np.ndarray,
    fit_mask: np.ndarray,
    integration_mask: np.ndarray,
    retention_time: float | None,
    params: ChromatographicPeakDeconvolutionParameters,
    min_smoothness: float | None,
    nominal_bounds: tuple[float, float] | None,
) -> tuple[
    np.ndarray,
    np.ndarray,
    list[np.ndarray],
    list[np.ndarray],
    list[float],
    DeconvolutionModel | None,
]:
    fit_indices = np.flatnonzero(fit_mask)
    integration_indices = np.flatnonzero(integration_mask)
    window_time = time[fit_mask]
    window_matrix = np.maximum(np.asarray(matrix[:, fit_mask], dtype=np.float64), 0.0)

    summed_window = (
        window_matrix[0]
        if window_matrix.shape[0] == 1
        else np.sum(window_matrix, axis=0)
    )
    window_bytes = window_matrix.tobytes()
    window_key = (window_bytes, window_matrix.shape, params, min_smoothness)
    windows = _probe.__dict__.setdefault("windows", {})
    prepared = windows.get(window_key)
    if prepared is None:
        prepared = _prepare_window(window_matrix, summed_window, params, min_smoothness)
        # Every plot is probed first; an export would store windows it never reads again.
        if getattr(_probe, "keys", None) is not None:
            if len(windows) >= 8192:  # As many as the fit caches keep.
                windows.clear()
            windows[window_key] = prepared
    if not prepared:
        fitted = None
    else:
        seed_indices, smoothed_summed = prepared
        _local_fit_context.entry = (
            window_bytes,
            tuple(seed_indices),
            smoothed_summed,
        )
        try:
            if len(seed_indices) < 2:
                fitted = _fit_single_component_model_cached(
                    window_time.tobytes(),
                    window_bytes,
                    window_matrix.shape,
                    params,
                    retention_time,
                )
            else:
                fitted = _fit_joint_component_model_cached(
                    window_time.tobytes(),
                    window_bytes,
                    window_matrix.shape,
                    params,
                    retention_time,
                )
        except rust_fitter.RustFitterError:
            raise
        except Exception:
            fitted = None
        finally:
            _local_fit_context.entry = None

        if fitted is not None and not _fit_reproduces_window(
            window_matrix,
            fitted,
            integration_mask=integration_mask[fit_mask],
        ):
            fitted = None
    if fitted is None:
        selected_mask = np.zeros_like(matrix, dtype=bool)
        selected_mask[:, integration_indices] = True
        return matrix.copy(), selected_mask, [], [], [], None

    target_rt = (
        retention_time
        if retention_time is not None
        else float(window_time[np.argmax(np.sum(window_matrix, axis=0))])
    )
    integration_left = float(time[integration_indices[0]])
    integration_right = float(time[integration_indices[-1]])
    selection_left, selection_right = nominal_bounds or (
        integration_left,
        integration_right,
    )
    in_window = [
        index
        for index, center in enumerate(fitted.centers)
        if selection_left < float(center) < selection_right
    ]
    if not in_window:
        selected = np.zeros_like(matrix, dtype=np.float64)
        selected_mask = np.zeros_like(matrix, dtype=bool)
        selected_mask[:, integration_indices] = True
        excluded = []
        excluded_masks = []
        for component_index in range(fitted.components.shape[0]):
            component_matrix = np.zeros_like(matrix, dtype=np.float64)
            component_matrix[:, fit_indices] = (
                fitted.baseline + fitted.components[component_index]
            )
            component_mask = np.zeros_like(matrix, dtype=bool)
            component_mask[:, fit_indices] = True
            excluded.append(component_matrix)
            excluded_masks.append(component_mask)
        return (
            selected,
            selected_mask,
            excluded,
            excluded_masks,
            [float(center) for center in fitted.centers],
            None,
        )

    selected_index = in_window[
        int(
            np.argmin(
                [abs(float(fitted.centers[index]) - float(target_rt)) for index in in_window]
            )
        )
    ]

    selected = np.zeros_like(matrix, dtype=np.float64)
    selected_mask = np.zeros_like(matrix, dtype=bool)
    selected[:, fit_indices] = fitted.baseline + fitted.components[selected_index]
    selected_mask[:, integration_indices] = True

    excluded: list[np.ndarray] = []
    excluded_masks: list[np.ndarray] = []
    for component_index in range(fitted.components.shape[0]):
        if component_index == selected_index:
            continue
        component_matrix = np.zeros_like(matrix, dtype=np.float64)
        component_matrix[:, fit_indices] = (
            fitted.baseline + fitted.components[component_index]
        )
        component_mask = np.zeros_like(matrix, dtype=bool)
        component_mask[:, fit_indices] = True
        excluded.append(component_matrix)
        excluded_masks.append(component_mask)

    model: DeconvolutionModel | None = None
    if (
        fitted.shape_params is not None
        and fitted.norms is not None
        and fitted.weights is not None
        and fitted.intercept is not None
        and integration_indices.size > 0
    ):
        model = DeconvolutionModel(
            x0=float(fitted.x0),
            shape_model=fitted.shape_model,
            shape_params=np.asarray(fitted.shape_params, dtype=np.float64),
            norms=np.asarray(fitted.norms, dtype=np.float64),
            intercept=np.maximum(np.asarray(fitted.intercept, dtype=np.float64), 0.0),
            weights=np.maximum(np.asarray(fitted.weights, dtype=np.float64), 0.0),
            selected_index=selected_index,
            fit_left=float(time[fit_indices[0]]),
            fit_right=float(time[fit_indices[-1]]),
            integration_left=float(time[integration_indices[0]]),
            integration_right=float(time[integration_indices[-1]]),
        )

    return (
        selected,
        selected_mask,
        excluded,
        excluded_masks,
        [float(center) for center in fitted.centers],
        model,
    )


def _prepare_window(
    window_matrix: np.ndarray,
    summed_window: np.ndarray,
    params: ChromatographicPeakDeconvolutionParameters,
    min_smoothness: float | None,
) -> tuple[()] | tuple[list[int], np.ndarray | None]:
    """The seed peaks and smoothed trace a fit starts from; empty when it is too messy to fit."""
    if _too_messy_to_fit(summed_window, min_smoothness):
        return ()
    smoothed_summed = (
        _smooth(summed_window, params.smooth_points)
        if summed_window.size >= 3 and float(np.max(summed_window)) > 0
        else None
    )
    _local_fit_context.smoothed = (window_matrix, params.smooth_points, smoothed_summed)
    try:
        return _candidate_peak_indices(window_matrix, params), smoothed_summed
    finally:
        _local_fit_context.smoothed = None


class FitMissing(Exception):
    """Raised by a fit cache while a render is probed for the fits it lacks."""


class FitNotCached(BaseException):
    """Ends an export task that needs a fit the caches lack.

    Not an ``Exception``, because a failed fit falls back to the raw trace.
    """


# Fits computed ahead of a render on worker processes (see fit_prefetch), keyed
# like the caches below; each is consumed once, on its cache miss.
_prefetched: dict[tuple, FittedComponentModel | None] = {}
_prefetched_lock = threading.Lock()
# Thread-local single-entry hand-off used when background callbacks seed the
# LRU caches so they cannot race with discard_prefetched() or GUI pops.
_local_prefetched = threading.local()
# While this thread's ``keys`` is a dict, cache misses record their key there, with the
# seeds and smoothed trace in ``_local_fit_context``, and raise FitMissing. While its
# ``cached_only`` is true they raise FitNotCached.
# ``windows`` holds the windows a probe prepared, for the render after it and for re-plots.
# Thread-local so a background export never probes a render.
_probe = threading.local()
# Thread-local hand-off of candidate seeds and smoothed trace from _deconvolve_matrix
# into a cache miss, here or on the worker a probe sends the fit to.
_local_fit_context = threading.local()


def _consume_local_fit_context(
    matrix_bytes: bytes,
) -> tuple[list[int] | None, np.ndarray | None]:
    entry = getattr(_local_fit_context, "entry", None)
    if entry is not None and entry[0] == matrix_bytes:
        _local_fit_context.entry = None
        return list(entry[1]), entry[2]
    return None, None


def _cached_fit(fit, *args) -> FittedComponentModel | None:
    key = (fit.__name__, *args)
    local_entry = getattr(_local_prefetched, "entry", None)
    if local_entry is not None and local_entry[0] == key:
        _local_prefetched.entry = None
        return local_entry[1]
    with _prefetched_lock:
        if key in _prefetched:
            return _prefetched.pop(key)
    if getattr(_probe, "cached_only", False):
        raise FitNotCached
    keys = getattr(_probe, "keys", None)
    if keys is not None:
        keys[key] = getattr(_local_fit_context, "entry", None)
        raise FitMissing
    return fit(*args)


def has_cached_fits() -> bool:
    """True when either in-process fit cache holds at least one entry."""
    return (
        _fit_single_component_model_cached.cache_info().currsize > 0
        or _fit_joint_component_model_cached.cache_info().currsize > 0
    )


@functools.lru_cache(maxsize=8192)
def _fit_single_component_model_cached(
    time_bytes: bytes,
    matrix_bytes: bytes,
    matrix_shape: tuple[int, int],
    params: ChromatographicPeakDeconvolutionParameters,
    target_rt: float | None = None,
) -> FittedComponentModel | None:
    return _cached_fit(
        _fit_single_from_bytes, time_bytes, matrix_bytes, matrix_shape, params, target_rt
    )


def _fit_single_from_bytes(
    time_bytes: bytes,
    matrix_bytes: bytes,
    matrix_shape: tuple[int, int],
    params: ChromatographicPeakDeconvolutionParameters,
    target_rt: float | None,
) -> FittedComponentModel | None:
    candidate_indices, summed_smoothed = _consume_local_fit_context(matrix_bytes)
    time = np.frombuffer(time_bytes, dtype=np.float64)
    matrix = np.frombuffer(matrix_bytes, dtype=np.float64).reshape(matrix_shape)
    cheap = dataclasses.replace(
        params,
        max_components=1,
        max_nfev=min(80, params.max_nfev),
    )
    return _fit_joint_component_model(
        time,
        matrix,
        cheap,
        target_rt=target_rt,
        candidate_indices=candidate_indices,
        summed_smoothed=summed_smoothed,
    )


@functools.lru_cache(maxsize=8192)
def _fit_joint_component_model_cached(
    time_bytes: bytes,
    matrix_bytes: bytes,
    matrix_shape: tuple[int, int],
    params: ChromatographicPeakDeconvolutionParameters,
    target_rt: float | None = None,
) -> FittedComponentModel | None:
    """Cache fits keyed by the windowed data so repeated calls reuse the result.

    The same window/stringency is fit many times per render (baseline, overlays,
    detailed plot) and on every offset drag, so identical inputs are common.

    The cache is sized to hold a full session's worth of distinct fits so that
    expensive fits computed while browsing compounds survive until export and are
    reused there instead of being recomputed. Entries are keyed by the exact
    window data plus settings, so a changed setting or re-extracted trace yields a
    different key and never returns a stale result; the cost is only memory (each
    entry is one window's small fit result).
    """
    return _cached_fit(
        _fit_joint_from_bytes, time_bytes, matrix_bytes, matrix_shape, params, target_rt
    )


def _fit_joint_from_bytes(
    time_bytes: bytes,
    matrix_bytes: bytes,
    matrix_shape: tuple[int, int],
    params: ChromatographicPeakDeconvolutionParameters,
    target_rt: float | None,
) -> FittedComponentModel | None:
    candidate_indices, summed_smoothed = _consume_local_fit_context(matrix_bytes)
    time = np.frombuffer(time_bytes, dtype=np.float64)
    matrix = np.frombuffer(matrix_bytes, dtype=np.float64).reshape(matrix_shape)
    return _fit_joint_component_model(
        time,
        matrix,
        params,
        target_rt=target_rt,
        candidate_indices=candidate_indices,
        summed_smoothed=summed_smoothed,
    )


def get_deconvolution_fit_cache_info():
    """Return cache statistics for the expensive joint-fit cache."""
    return _fit_joint_component_model_cached.cache_info()


def _linear_percentile_axis1(sorted_y: np.ndarray, q: float) -> np.ndarray:
    """Linear percentile along axis 1 on a pre-sorted 2-D array (matches numpy.percentile)."""
    n = sorted_y.shape[1]
    if n == 1:
        return sorted_y[:, 0]
    pos = (q / 100.0) * (n - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    a = sorted_y[:, lo]
    b = sorted_y[:, hi]
    if frac == 0.0:
        return a
    diff = b - a
    return b - diff * (1.0 - frac) if frac >= 0.5 else a + diff * frac


def _channel_scale(y: np.ndarray, max_y: float) -> np.ndarray:
    """Robust per-channel intensity scale (95th minus 10th percentile, floored)."""
    sorted_y = np.sort(y, axis=1)
    spread = _linear_percentile_axis1(sorted_y, 95.0) - _linear_percentile_axis1(
        sorted_y, 10.0
    )
    return np.maximum(spread, max(max_y * 1e-6, np.finfo(float).eps))


def _fit_joint_component_model(
    time: np.ndarray,
    matrix: np.ndarray,
    params: ChromatographicPeakDeconvolutionParameters,
    target_rt: float | None = None,
    *,
    candidate_indices: list[int] | None = None,
    summed_smoothed: np.ndarray | None = None,
) -> FittedComponentModel | None:
    if time.size < 5 or matrix.size == 0:
        return None

    x = np.asarray(time, dtype=np.float64)
    y = np.maximum(np.asarray(matrix, dtype=np.float64), 0.0)
    channels, points = y.shape
    x0 = float(x[0])
    x_rel = x - x0
    x_span = float(x_rel[-1] - x_rel[0])
    if x_span <= 0 or channels == 0 or points == 0:
        return None

    dt = float(np.median(np.diff(x))) if x.size > 1 else x_span
    min_sigma = max(dt, x_span / 500.0)
    max_y = max(float(np.max(y)), np.finfo(float).eps)
    channel_scale = _channel_scale(y, max_y)

    # Data-driven width estimate from the dominant peak, so the initial sigma and
    # the sigma upper bound track the actual peaks instead of half the window.
    summed = y[0] if channels == 1 else np.sum(y, axis=0)
    if summed_smoothed is None and summed.size >= 3 and float(np.max(summed)) > 0:
        summed_smoothed = _smooth(summed, params.smooth_points)
    typical_sigma = _estimate_peak_sigma(summed, dt, params, smoothed=summed_smoothed)
    init_sigma = float(np.clip(typical_sigma if typical_sigma > 0 else min_sigma * 2.0,
                               min_sigma, x_span))
    max_sigma = min(max(min_sigma * 4.0, init_sigma * 4.0), x_span)

    if candidate_indices is not None:
        raw_seeds = candidate_indices
    else:
        _local_fit_context.smoothed = (y, params.smooth_points, summed_smoothed)
        try:
            raw_seeds = _candidate_peak_indices(y, params)
        finally:
            _local_fit_context.smoothed = None
    seed_indices = _prioritize_target_seed(
        raw_seeds,
        x,
        target_rt,
    )
    max_components = max(1, min(params.max_components, len(seed_indices), points // 3))

    best: FittedComponentModel | None = None
    for component_count in range(1, max_components + 1):
        initial_centers = sorted(
            float(x_rel[index]) for index in seed_indices[:component_count]
        )
        best_at_count: FittedComponentModel | None = None
        for shape_model in params.shape_models:
            fitted = _fit_shape_candidate(
                x_rel,
                y,
                initial_centers,
                shape_model,
                min_sigma,
                max_sigma,
                init_sigma,
                max_y,
                params,
                channel_scale=channel_scale,
            )
            if fitted is None or not _is_usable_fit(fitted, params):
                continue
            fitted = FittedComponentModel(
                baseline=fitted.baseline,
                components=fitted.components,
                centers=fitted.centers + x0,
                bic=fitted.bic,
                rss=fitted.rss,
                shape_model=fitted.shape_model,
                shape_params=fitted.shape_params,
                norms=fitted.norms,
                weights=fitted.weights,
                intercept=fitted.intercept,
                x0=x0,
            )
            if best_at_count is None or fitted.bic < best_at_count.bic - params.bic_improvement:
                best_at_count = fitted
            # Only escalate to a more flexible shape if the current fit still
            # leaves structured residuals; clean peaks stop at the simplest model.
            if shape_model == params.shape_models[-1] or not _has_structured_residuals(fitted, y):
                break

        if best_at_count is None:
            continue
        if best is None or best_at_count.bic < best.bic - params.bic_improvement:
            best = best_at_count
        else:
            # Adding a component no longer improves the fit; stop growing.
            break

    return best


def _fit_shape_candidate(
    x_rel: np.ndarray,
    y: np.ndarray,
    initial_centers: list[float],
    shape_model: PeakShapeModel,
    min_sigma: float,
    max_sigma: float,
    init_sigma: float,
    max_y: float,
    params: ChromatographicPeakDeconvolutionParameters,
    *,
    channel_scale: np.ndarray | None = None,
) -> FittedComponentModel | None:
    channels, points = y.shape
    component_count = len(initial_centers)
    param_count = _shape_param_count(shape_model)
    if channel_scale is None:
        channel_scale = _channel_scale(y, max_y)
    y_t = y.T
    ridge = 1e-12 * np.eye(1 + component_count)
    ones = np.ones(points)

    # Only the shape parameters are optimized nonlinearly; the per-channel
    # baseline and component weights are linear, so they are recovered with a
    # non-negative least-squares solve for any trial shape (variable projection).
    initial: list[float] = []
    lower: list[float] = []
    upper: list[float] = []
    for center in initial_centers:
        initial.extend(_initial_shape_params(shape_model, center, init_sigma))
        low, high = _shape_param_bounds(shape_model, x_rel, min_sigma, max_sigma)
        lower.extend(low)
        upper.extend(high)

    def solve_linear(
        shape_matrix: np.ndarray, enforce_nonneg: bool = False, normal=None
    ) -> tuple[np.ndarray, np.ndarray]:
        # Cheap unconstrained solve via the tiny (1+K)x(1+K) normal equations.
        # During optimization this runs on every residual evaluation, so it must
        # be fast; non-negativity is only enforced once on the final fit, where a
        # per-channel NNLS cleans up any channel with a negative coefficient.
        design, gram = normal or _normal_equations(shape_matrix, ones, ridge)
        coef = np.linalg.solve(gram, design.T @ y_t)
        if enforce_nonneg:
            for channel in np.flatnonzero(np.any(coef < 0.0, axis=0)):
                coef[:, channel], _ = nnls(design, y[channel])
        return coef[0], coef[1:].T

    # least_squares asks for the Jacobian at the point whose residual it just
    # evaluated, so the residual keeps its raw shapes, normalised shapes, and
    # normal equations for it.
    last_evaluation: dict = {}

    def residual(values: np.ndarray) -> np.ndarray:
        values_matrix = np.asarray(values, dtype=np.float64).reshape(
            component_count, param_count
        )
        raw = _raw_component_shapes(x_rel, shape_model, values_matrix)
        shape_matrix = _normalize_rows(raw)
        design, gram = _normal_equations(shape_matrix, ones, ridge)
        coef = np.linalg.solve(gram, design.T @ y_t)
        last_evaluation.clear()
        last_evaluation[values_matrix.tobytes()] = (
            raw,
            shape_matrix,
            design,
            gram,
        )
        baseline = coef[0]
        weights = coef[1:].T
        model = baseline[:, None] + weights @ shape_matrix
        return ((model - y) / channel_scale[:, None]).ravel()

    def jacobian(values: np.ndarray) -> np.ndarray:
        values_matrix = np.asarray(values, dtype=np.float64).reshape(
            component_count, param_count
        )
        return _variable_projection_jacobian(
            x_rel,
            shape_model,
            values_matrix,
            y,
            ones,
            ridge,
            channel_scale,
            evaluated=last_evaluation.get(values_matrix.tobytes()),
        )

    x0_arr = np.asarray(initial, dtype=np.float64)
    lower_arr = np.asarray(lower, dtype=np.float64)
    upper_arr = np.asarray(upper, dtype=np.float64)

    if rust_fitter.is_available():
        rust_out = rust_fitter.fit_shape_candidate_rust(
            x_rel,
            y,
            channel_scale,
            shape_model,
            x0_arr,
            lower_arr,
            upper_arr,
            component_count,
            params.max_nfev,
        )
        if rust_out is None:
            return None
        result_x, result_status = rust_out
        result_success = result_status > 0
    else:
        try:
            result = least_squares(
                residual,
                x0=x0_arr,
                bounds=(lower_arr, upper_arr),
                jac=jacobian,
                x_scale="jac",
                max_nfev=params.max_nfev,
            )
        except Exception:
            return None
        result_x = result.x
        result_status = result.status
        result_success = result.success

    # status 0 is max_nfev. Keep that only on the cheap 1-component path.
    if not result_success and (params.max_components != 1 or result_status != 0):
        return None
    if not np.all(np.isfinite(result_x)):
        return None

    # Order parameters by centre once so shapes, norms, and continuous-model
    # parameters come from a single _raw_component_shapes evaluation.
    ordered_params = np.asarray(result_x, dtype=np.float64).reshape(
        component_count, param_count
    )
    if component_count > 1:
        ordered_params = ordered_params[np.argsort(ordered_params[:, 0])]
    centers = ordered_params[:, 0]
    raw_shapes = _raw_component_shapes(x_rel, shape_model, ordered_params)
    norms = np.max(raw_shapes, axis=1)
    shape_matrix = _normalize_rows(raw_shapes, max_shapes=norms)
    intercept, weights = solve_linear(shape_matrix, enforce_nonneg=True)
    # Two centres closer than one sigma are not two peaks. Checked after the solve, because
    # a solve that raises ends the whole window's fit.
    if component_count > 1 and np.min(np.diff(centers)) < min_sigma:
        return None
    baseline = np.repeat(intercept[:, None], points, axis=1)
    components = weights.T[:, :, None] * shape_matrix[:, None, :]
    scaled_residual = (baseline + np.sum(components, axis=0) - y) / channel_scale[:, None]
    rss = float(np.sum(scaled_residual**2))
    observation_count = int(y.size)
    parameter_count = channels * (1 + component_count) + int(result_x.size)
    bic = observation_count * np.log(max(rss / observation_count, np.finfo(float).eps))
    bic += parameter_count * np.log(max(observation_count, 2))

    return FittedComponentModel(
        baseline=np.maximum(baseline, 0.0),
        components=np.maximum(components, 0.0),
        centers=centers,
        bic=float(bic),
        rss=rss,
        shape_model=shape_model,
        shape_params=ordered_params,
        norms=norms,
        weights=np.maximum(weights, 0.0),
        intercept=np.maximum(intercept, 0.0),
        x0=0.0,
    )


def _prioritize_target_seed(
    indices: list[int],
    time: np.ndarray,
    target_rt: float | None,
) -> list[int]:
    if target_rt is None or not indices:
        return indices
    nearest = min(indices, key=lambda index: abs(float(time[index]) - float(target_rt)))
    return [nearest] + [index for index in indices if index != nearest]


def _candidate_peak_indices(
    matrix: np.ndarray, params: ChromatographicPeakDeconvolutionParameters
) -> list[int]:
    summed = matrix[0] if matrix.shape[0] == 1 else np.sum(matrix, axis=0)
    traces = (summed,) if matrix.shape[0] == 1 else (summed, *matrix)
    smoothed_hint = getattr(_local_fit_context, "smoothed", None)
    summed_smoothed = (
        smoothed_hint[2]
        if smoothed_hint is not None
        and smoothed_hint[0] is matrix
        and smoothed_hint[1] == params.smooth_points
        else None
    )
    candidates: list[tuple[int, float]] = []

    for trace_index, trace in enumerate(traces):
        pre_smoothed = summed_smoothed if trace_index == 0 else None
        for component in _detect_components(trace, params, smoothed=pre_smoothed):
            candidates.append((component.apex, float(trace[component.apex])))
        for apex in _detect_shoulder_indices(trace, params):
            candidates.append((apex, float(trace[apex])))

    if not candidates:
        candidates.append((int(np.argmax(summed)), float(np.max(summed))))

    min_distance = max(1, int(np.floor(params.min_width_points / 2.0)))
    candidates.sort(key=lambda item: item[1], reverse=True)
    merged: list[tuple[int, float]] = []
    for index, score in candidates:
        if all(abs(index - kept_index) > min_distance for kept_index, _ in merged):
            merged.append((index, score))

    # find_peaks misses a peak clipped at the EIC extract edge.
    if len(merged) < 2:
        leftover = _leftover_peak_index(
            summed,
            exclude_indices=[index for index, _ in merged],
            min_height_fraction=params.min_height_fraction,
        )
        if leftover is not None:
            merged.append((leftover, float(summed[leftover])))

    merged.sort(key=lambda item: item[1], reverse=True)
    return [index for index, _ in merged]


def _leftover_peak_index(
    trace: np.ndarray,
    *,
    exclude_indices: list[int],
    min_height_fraction: float,
) -> int | None:
    """Return the strongest remaining maximum after known peaks are blanked."""
    y = np.maximum(np.asarray(trace, dtype=np.float64), 0.0)
    if y.size < 3:
        return None
    peak = float(np.max(y))
    if peak <= 0:
        return None
    suppressed = y.copy()
    for index in exclude_indices:
        apex = int(index)
        half = float(y[apex]) * 0.5
        left = apex
        while left > 0 and y[left] >= half:
            left -= 1
        right = apex
        while right < y.size - 1 and y[right] >= half:
            right += 1
        suppressed[left : right + 1] = 0.0
    leftover_index = int(np.argmax(suppressed))
    leftover_height = float(suppressed[leftover_index])
    if leftover_height < peak * min_height_fraction:
        return None
    # The cut face of a blanked peak is a slope, not a second apex.
    if leftover_index == 0:
        if y[0] < y[1]:
            return None
    elif leftover_index == y.size - 1:
        if y[-1] < y[-2]:
            return None
    elif y[leftover_index] < y[leftover_index - 1] or y[leftover_index] < y[leftover_index + 1]:
        return None
    return leftover_index


def _has_structured_residuals(fitted: FittedComponentModel, y: np.ndarray) -> bool:
    """True if fit residuals are autocorrelated, signalling a wrong peak shape.

    White residuals mean the simpler model already fits, so a clean peak does
    not need to escalate to bi-Gaussian or EMG.
    """
    residual = fitted.baseline + np.sum(fitted.components, axis=0) - y
    if residual.shape[1] < 3:
        return False
    residual = residual - residual.mean(axis=1, keepdims=True)
    denominator = float(np.sum(residual**2))
    if denominator <= np.finfo(float).eps:
        return False
    lag1 = float(np.sum(residual[:, :-1] * residual[:, 1:]))
    return lag1 / denominator > 0.4


def _is_usable_fit(
    fitted: FittedComponentModel, params: ChromatographicPeakDeconvolutionParameters
) -> bool:
    if fitted.components.size == 0 or not np.isfinite(fitted.bic):
        return False

    component_by_channel = np.sum(fitted.components, axis=2)
    channel_totals = np.sum(component_by_channel, axis=0)
    if float(np.sum(channel_totals)) <= 0:
        return False
    channel_totals = np.maximum(channel_totals, np.finfo(float).eps)
    component_channel_fraction = component_by_channel / channel_totals[None, :]
    if np.any(np.max(component_channel_fraction, axis=1) < params.min_component_fraction):
        return False

    return bool(np.all(np.isfinite(fitted.components)))


def _too_messy_to_fit(
    summed: np.ndarray, min_smoothness: float | None
) -> bool:
    """Return True when a window is too noisy/flat to be worth deconvolving.

    Fitting a multi-component model to a very messy or near-flat window is the
    most expensive case (it defeats every early-stop heuristic and the result is
    usually discarded anyway), and drawing such a fit is misleading.

    We score smoothness by the lag-1 autocorrelation of the first differences:
    a real elution peak rises then falls, so consecutive slopes share sign
    (positive score) regardless of how sparsely or weakly it is sampled, whereas
    noise alternates sign (score near -0.5). Because the score is weighted by
    slope magnitude, a clear peak on a noisy baseline still scores positive,
    while a window dominated by noise scores low and is skipped.

    ``min_smoothness`` is the threshold from the active noise-gate preset, or
    ``None`` to disable the gate (only flat/degenerate windows are skipped).
    """
    if min_smoothness is None:
        return False
    y = np.maximum(np.asarray(summed, dtype=np.float64), 0.0)
    if y.size < 5 or float(np.max(y)) <= 0.0:
        return True
    diffs = np.diff(y)
    denominator = float(np.sum(diffs[:-1] ** 2 + diffs[1:] ** 2)) / 2.0
    if denominator <= np.finfo(float).eps:
        return True  # flat window: nothing to fit
    smoothness = float(np.sum(diffs[:-1] * diffs[1:])) / denominator
    return smoothness < min_smoothness


def _fit_reproduces_window(
    window_matrix: np.ndarray,
    fitted: FittedComponentModel,
    integration_mask: np.ndarray,
) -> bool:
    recon = fitted.baseline + np.sum(fitted.components, axis=0)
    recon = recon[:, integration_mask]
    raw = np.asarray(window_matrix, dtype=np.float64)[:, integration_mask]
    denominator = float(np.sum(raw ** 2))
    if denominator <= np.finfo(float).eps:
        return False
    rel_residual = float(np.sum((recon - raw) ** 2)) / denominator
    return rel_residual <= FIT_QUALITY_MAX_REL_RESIDUAL


def _estimate_peak_sigma(
    summed: np.ndarray,
    dt: float,
    params: ChromatographicPeakDeconvolutionParameters,
    *,
    smoothed: np.ndarray | None = None,
) -> float:
    """Estimate a characteristic peak sigma from the dominant peak's FWHM."""
    if smoothed is None:
        smoothed = _smooth(np.maximum(summed, 0.0), params.smooth_points)
    if smoothed.size < 3 or float(np.max(smoothed)) <= 0:
        return 0.0
    apex = int(np.argmax(smoothed))
    try:
        # Flat/degenerate windows make SciPy emit a PeakPropertyWarning about
        # zero width/prominence. We already treat a zero result as "no usable
        # peak", so silence it here; otherwise it floods the console once per
        # fit during a full export (the dedup registry gets reset by other
        # catch_warnings blocks elsewhere), which is noisy and slows the run.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            fwhm_points = float(peak_widths(smoothed, [apex], rel_height=0.5)[0][0])
    except Exception:
        return 0.0
    return fwhm_points * dt / 2.3548 if fwhm_points > 0 else 0.0


def _initial_shape_params(
    shape_model: PeakShapeModel, center: float, init_sigma: float
) -> list[float]:
    if shape_model == "gaussian":
        return [center, init_sigma]
    if shape_model == "bi_gaussian":
        return [center, init_sigma, init_sigma]
    return [center, init_sigma, init_sigma]


def _shape_param_bounds(
    shape_model: PeakShapeModel,
    x_rel: np.ndarray,
    min_sigma: float,
    max_sigma: float,
) -> tuple[list[float], list[float]]:
    center_bounds = [float(x_rel[0]), float(x_rel[-1])]
    if shape_model == "gaussian":
        return [center_bounds[0], min_sigma], [center_bounds[1], max_sigma]
    if shape_model == "bi_gaussian":
        return (
            [center_bounds[0], min_sigma, min_sigma],
            [center_bounds[1], max_sigma, max_sigma],
        )
    return (
        [center_bounds[0], min_sigma, min_sigma],
        [center_bounds[1], max_sigma, max_sigma * 4.0],
    )


def _shape_param_count(shape_model: PeakShapeModel) -> int:
    return 2 if shape_model == "gaussian" else 3


def _normalize_rows(
    shapes: np.ndarray, *, max_shapes: np.ndarray | None = None
) -> np.ndarray:
    if shapes.shape[0] == 1:
        m = float(max_shapes[0]) if max_shapes is not None else float(shapes[0].max())
        if m > 0.0 and math.isfinite(m):
            return shapes / m
        return np.zeros_like(shapes, dtype=np.float64)
    if max_shapes is None:
        max_shapes = np.max(shapes, axis=1)
    normalized = np.zeros_like(shapes, dtype=np.float64)
    valid = (max_shapes > 0) & np.isfinite(max_shapes)
    normalized[valid] = shapes[valid] / max_shapes[valid, None]
    return normalized


def _raw_component_shapes(
    x_rel: np.ndarray, shape_model: PeakShapeModel, values_matrix: np.ndarray
) -> np.ndarray:
    """Un-normalised shape of every component (K, n) on an arbitrary time grid."""
    if shape_model == "gaussian":
        center = values_matrix[:, 0, None]
        sigma = values_matrix[:, 1, None]
        return np.exp(-0.5 * ((x_rel[None, :] - center) / sigma) ** 2)
    if shape_model == "bi_gaussian":
        center = values_matrix[:, 0, None]
        sigma = np.where(
            x_rel[None, :] < center,
            values_matrix[:, 1, None],
            values_matrix[:, 2, None],
        )
        return np.exp(-0.5 * ((x_rel[None, :] - center) / sigma) ** 2)
    u, z, sigma, tau = _emg_terms(x_rel, values_matrix)
    ratio = sigma / tau
    # erfcx overflows for z << 0; there the shape equals
    # exp(ratio**2/2 - u*ratio) * erfc(z), whose exponent is below -ratio**2/2.
    return np.where(
        z < 0.0,
        np.exp(np.minimum(0.5 * ratio**2 - u * ratio, 0.0)) * erfc(z),
        np.exp(-0.5 * u**2) * erfcx(np.maximum(z, 0.0)),
    )


def _emg_terms(
    x_rel: np.ndarray, values_matrix: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """EMG reduced variables u and z, plus the floored sigma and tau.

    The leading 1/(2*tau) constant is dropped because the shape is
    max-normalized later.
    """
    eps = np.finfo(np.float64).eps
    center = values_matrix[:, 0, None]
    sigma = np.maximum(values_matrix[:, 1, None], eps)
    tau = np.maximum(values_matrix[:, 2, None], eps)
    u = (x_rel[None, :] - center) / sigma
    return u, (sigma / tau - u) / np.sqrt(2.0), sigma, tau


def _component_shapes(
    x_rel: np.ndarray, shape_model: PeakShapeModel, values_matrix: np.ndarray
) -> np.ndarray:
    """Max-normalized shape of every component, one row per component."""
    return _normalize_rows(_raw_component_shapes(x_rel, shape_model, values_matrix))


def _component_shape_gradients(
    x_rel: np.ndarray,
    shape_model: PeakShapeModel,
    values_matrix: np.ndarray,
    raw: np.ndarray | None = None,
    shapes: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Normalized shapes (K, n) and their derivatives (K, p, n).

    ``raw`` and ``shapes`` may be passed when already computed at ``values_matrix``.
    """
    if raw is None:
        raw = _raw_component_shapes(x_rel, shape_model, values_matrix)
    center = values_matrix[:, 0, None]
    if shape_model == "gaussian":
        sigma = values_matrix[:, 1, None]
        u = (x_rel[None, :] - center) / sigma
        raw_gradients = np.stack((raw * u / sigma, raw * u**2 / sigma), axis=1)
    elif shape_model == "bi_gaussian":
        left = x_rel[None, :] < center
        sigma = np.where(left, values_matrix[:, 1, None], values_matrix[:, 2, None])
        u = (x_rel[None, :] - center) / sigma
        sigma_gradient = raw * u**2 / sigma
        raw_gradients = np.stack(
            (raw * u / sigma, sigma_gradient * left, sigma_gradient * ~left), axis=1
        )
    else:
        u, z, sigma, tau = _emg_terms(x_rel, values_matrix)
        # d erfcx(z)/dz = 2 z erfcx(z) - 2/sqrt(pi), written via raw to stay finite.
        through_z = 2.0 * z * raw - 2.0 / np.sqrt(np.pi) * np.exp(-0.5 * u**2)
        raw_gradients = np.stack(
            (
                raw * u / sigma + through_z / (sigma * np.sqrt(2.0)),
                raw * u**2 / sigma + through_z * (1.0 / tau + u / sigma) / np.sqrt(2.0),
                -through_z * sigma / (tau**2 * np.sqrt(2.0)),
            ),
            axis=1,
        )

    if shapes is None:
        shapes = _normalize_rows(raw)
    if raw.shape[0] == 1:
        max_idx = int(np.argmax(raw[0]))
        max_val = float(raw[0, max_idx])
        if max_val > 0.0 and math.isfinite(max_val):
            max_grad = raw_gradients[0, :, max_idx]
            gradients = (
                raw_gradients - shapes[0:1, None, :] * max_grad[None, :, None]
            ) / max_val
            return shapes, gradients
        return shapes, np.zeros_like(raw_gradients)
    max_shapes = np.max(raw, axis=1)
    valid = (max_shapes > 0) & np.isfinite(max_shapes)
    max_gradients = np.take_along_axis(
        raw_gradients, np.argmax(raw, axis=1)[:, None, None], axis=2
    ).squeeze(axis=2)
    gradients = np.zeros_like(raw_gradients)
    gradients[valid] = (
        raw_gradients[valid] - shapes[valid, None, :] * max_gradients[valid, :, None]
    ) / max_shapes[valid, None, None]
    return shapes, gradients


def _normal_equations(
    shape_matrix: np.ndarray, ones: np.ndarray, ridge: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    # Match np.column_stack's memory layout (C for K=1, F for K>1) so BLAS keeps bit-exact rounding.
    order = "F" if shape_matrix.shape[0] > 1 else "C"
    design = np.empty(
        (ones.size, 1 + shape_matrix.shape[0]), dtype=np.float64, order=order
    )
    design[:, 0] = 1.0
    design[:, 1:] = shape_matrix.T
    return design, design.T @ design + ridge


def _variable_projection_jacobian(
    x_rel: np.ndarray,
    shape_model: PeakShapeModel,
    values_matrix: np.ndarray,
    y: np.ndarray,
    ones: np.ndarray,
    ridge: np.ndarray,
    channel_scale: np.ndarray,
    evaluated: tuple | None = None,
) -> np.ndarray:
    """Golub-Pereyra derivative of the variable-projection residual.

    The intercept and weights are re-solved at every trial shape, so the
    derivative is ``(I - D G^-1 D^T) D_q coef + D G^-1 D_q^T r`` rather than
    ``weights * dS/dtheta``. Must stay consistent with ``solve_linear``.
    """
    component_count, param_count = values_matrix.shape
    channels, points = y.shape
    if evaluated is None:
        shapes, gradients = _component_shape_gradients(x_rel, shape_model, values_matrix)
        design, gram = _normal_equations(shapes, ones, ridge)
    else:
        raw, shapes, design, gram = evaluated
        shapes, gradients = _component_shape_gradients(
            x_rel, shape_model, values_matrix, raw=raw, shapes=shapes
        )
    gram_inv_design_t = np.linalg.solve(gram, design.T)
    coef = gram_inv_design_t @ y.T
    residual = y.T - design @ coef

    column_count = component_count * param_count
    grads = gradients.reshape(column_count, points)

    weights = coef[1:]
    component_of_column = np.repeat(np.arange(component_count), param_count)
    naive = grads.T[:, None, :] * weights[component_of_column].T[None, :, :]
    flat = naive.reshape(points, channels * column_count)
    projected = flat - design @ (gram_inv_design_t @ flat)
    projected = projected.reshape(points, channels, column_count)

    design_gram_inv = gram_inv_design_t.T
    feedback = (
        design_gram_inv[:, component_of_column + 1][:, None, :]
        * (grads @ residual).T[None, :, :]
    )
    jac = (projected + feedback) / channel_scale[None, :, None]
    return np.transpose(jac, (1, 0, 2)).reshape(channels * points, column_count)


def _masked_result(
    time: np.ndarray, intensity: np.ndarray, mask: np.ndarray
) -> EICChromatographicPeakDeconvolutionResult:
    matrix, was_1d = _as_trace_matrix(np.asarray(intensity, dtype=np.float64))
    selected_mask = np.zeros_like(matrix, dtype=bool)
    if mask.size == matrix.shape[1]:
        selected_mask[:, mask] = True
    trace = np.sum(matrix, axis=0) if matrix.size else np.array([], dtype=np.float64)
    center = float(time[np.argmax(trace)]) if trace.size == time.size else None
    return EICChromatographicPeakDeconvolutionResult(
        selected=np.asarray(intensity, dtype=np.float64),
        selected_mask=_restore_shape(selected_mask, was_1d),
        excluded=[],
        excluded_masks=[],
        selected_center=center,
        component_centers=[center] if center is not None else [],
    )


def _unchanged_result(
    time: np.ndarray, intensity: np.ndarray
) -> EICChromatographicPeakDeconvolutionResult:
    if time.size and intensity.size:
        matrix, _ = _as_trace_matrix(np.asarray(intensity, dtype=np.float64))
        trace = np.sum(matrix, axis=0)
        center = float(time[np.argmax(trace)]) if trace.size == time.size else None
    else:
        center = None
    return EICChromatographicPeakDeconvolutionResult(
        selected=np.asarray(intensity, dtype=np.float64),
        selected_mask=np.ones_like(np.asarray(intensity), dtype=bool),
        excluded=[],
        excluded_masks=[],
        selected_center=center,
        component_centers=[center] if center is not None else [],
    )


def _as_trace_matrix(intensity: np.ndarray) -> tuple[np.ndarray, bool]:
    if intensity.ndim == 1:
        return intensity.reshape(1, -1), True
    if intensity.ndim == 2:
        return intensity, False
    return intensity.reshape(1, -1), True


def _restore_shape(matrix: np.ndarray, was_1d: bool) -> np.ndarray:
    return matrix[0] if was_1d else matrix


def _window_mask(
    time: np.ndarray,
    retention_time: float | None,
    loffset: float | None,
    roffset: float | None,
) -> np.ndarray:
    if retention_time is None or loffset is None or roffset is None:
        return np.ones(time.shape, dtype=bool)
    return (time > retention_time - loffset) & (time < retention_time + roffset)


def _deconvolution_fit_mask(
    time: np.ndarray,
    retention_time: float | None,
    loffset: float | None,
    roffset: float | None,
) -> np.ndarray:
    if retention_time is None:
        return np.ones(time.shape, dtype=bool)

    context = max(
        MIN_DECONVOLUTION_CONTEXT_MINUTES,
        max(float(loffset or 0.0), float(roffset or 0.0)) + DEFAULT_RT_WINDOW_BUFFER,
    )
    return (time >= retention_time - context) & (time <= retention_time + context)


def _smooth(y: np.ndarray, points: int) -> np.ndarray:
    if points <= 1 or y.size < points:
        return y.astype(np.float64, copy=True)
    if points % 2 == 0:
        points += 1
    pad = points // 2
    padded = np.pad(y, pad_width=pad, mode="edge")
    kernel = np.ones(points, dtype=np.float64) / points
    return np.convolve(padded, kernel, mode="valid")


def _detect_components(
    detection_trace: np.ndarray,
    params: ChromatographicPeakDeconvolutionParameters,
    *,
    smoothed: np.ndarray | None = None,
) -> list[ComponentWindow]:
    if smoothed is None:
        y = np.maximum(np.asarray(detection_trace, dtype=np.float64), 0.0)
        if y.size < 3 or float(np.max(y)) <= 0:
            return []
        smoothed = _smooth(y, params.smooth_points)
    elif smoothed.size < 3:
        return []
    y_min = float(np.min(smoothed))
    y_range = float(np.max(smoothed) - y_min)
    if y_range <= 0:
        return []

    peaks, properties = find_peaks(
        smoothed,
        height=y_min + params.min_height_fraction * y_range,
        prominence=params.min_prominence_fraction * y_range,
    )
    if peaks.size == 0:
        return []

    widths = peak_widths(smoothed, peaks, rel_height=0.5)[0]
    keep = widths >= params.min_width_points
    peaks = peaks[keep]
    if peaks.size == 0:
        return []

    order = np.argsort(peaks)
    peaks = peaks[order]
    left_bases = properties["left_bases"][keep][order]
    right_bases = properties["right_bases"][keep][order]

    split_points: list[int] = []
    for left_peak, right_peak in zip(peaks[:-1], peaks[1:]):
        valley_offset = int(np.argmin(smoothed[left_peak : right_peak + 1]))
        split_points.append(int(left_peak + valley_offset))

    components: list[ComponentWindow] = []
    for i, peak in enumerate(peaks):
        left = int(left_bases[i]) if i == 0 else split_points[i - 1] + 1
        right = int(right_bases[i]) if i == len(peaks) - 1 else split_points[i]
        if right > left:
            components.append(ComponentWindow(left=left, apex=int(peak), right=right))

    return components


def _detect_shoulder_indices(
    trace: np.ndarray, params: ChromatographicPeakDeconvolutionParameters
) -> list[int]:
    """Detect shoulder apices: components on a flank with no own local maximum.

    A shoulder never forms a local maximum, so ``find_peaks`` misses it, but it
    does show up as a distinct region of strong downward curvature. We therefore
    look for prominent peaks in the *negative second derivative* of the smoothed
    trace: a clean single peak has one curvature maximum (its apex) and yields
    nothing extra, while a shoulder adds a second one on the flank. The second
    derivative amplifies noise, so we smooth a little more than the detection
    smoothing and keep only candidates sitting on a meaningful part of the peak.

    Returns an empty list unless the level enables shoulder detection
    (``shoulder_curvature_fraction > 0``). These are only *seed candidates*: the
    BIC component-count test and the post-fit quality net still decide whether a
    split is actually kept, and at the levels where this is enabled the EMG model
    is available to explain genuine tailing as a single component rather than
    being split.
    """
    if params.shoulder_curvature_fraction <= 0.0:
        return []
    y = np.maximum(np.asarray(trace, dtype=np.float64), 0.0)
    if y.size < 5 or float(np.max(y)) <= 0:
        return []
    smoothed = _smooth(y, max(params.smooth_points, 5))
    y_min = float(np.min(smoothed))
    y_range = float(np.max(smoothed) - y_min)
    if y_range <= 0:
        return []
    # Local maxima of the concavity (= -second derivative) mark the strongest
    # downward-curving points: the apex and any shoulders.
    concavity = -np.gradient(np.gradient(smoothed))
    concavity_range = float(np.max(concavity) - np.min(concavity))
    if concavity_range <= 0:
        return []
    peaks, _ = find_peaks(
        concavity,
        prominence=params.shoulder_curvature_fraction * concavity_range,
    )
    height_floor = y_min + params.min_height_fraction * y_range
    return [int(index) for index in peaks if smoothed[index] >= height_floor]
