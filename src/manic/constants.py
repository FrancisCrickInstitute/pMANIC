"""
Central constants and configuration values for MANIC application.

This module consolidates existing magic numbers and configuration
parameters used throughout the application.
"""

# ============================================================================
# Plotting Constants  
# ============================================================================

# Scientific notation threshold for Y-axis
SCIENTIFIC_NOTATION_THRESHOLD = 10000

# Plot rendering parameters
PLOT_DPI = 80  # DPI for matplotlib figures
PLOT_GRID_LINEWIDTH = 0.5  # Grid line width

# Plot dimensions
PLOT_FIGURE_WIDTH = 6  # Default figure width
PLOT_FIGURE_HEIGHT = 3  # Default figure height

# Plot margins (for subplot adjustment)
PLOT_MARGIN_LEFT = 0.1
PLOT_MARGIN_RIGHT = 0.95
PLOT_MARGIN_TOP = 0.92
PLOT_MARGIN_BOTTOM = 0.15

# Font sizes
PLOT_TITLE_FONTSIZE = 10
PLOT_LABEL_FONTSIZE = 9
PLOT_TICK_FONTSIZE = 8
PLOT_TITLE_PADDING = 5

# Line and stem widths
PLOT_LINE_WIDTH = 2
PLOT_STEM_WIDTH = 1
PLOT_GUIDELINE_WIDTH = 1
PLOT_AXIS_SPINE_WIDTH = 0.5

# ============================================================================
# Dialog Window Constants
# ============================================================================

# DetailedPlotDialog dimensions
DETAILED_DIALOG_WIDTH = 1400
DETAILED_DIALOG_HEIGHT = 1300  # Further increased default height for Windows
DETAILED_DIALOG_SCREEN_RATIO = 0.9  # Reduced to leave more space for taskbars/menus

# Plot heights in detailed view
DETAILED_TIC_HEIGHT = 450

# ============================================================================
# UI Component Constants
# ============================================================================

# Toolbar dimensions
TOOLBAR_MAX_HEIGHT = 30

# ============================================================================
# Data Processing Constants
# ============================================================================

# Mass tolerance defaults
DEFAULT_MASS_TOLERANCE = 0.2  # Da
MS_TIME_TOLERANCE = 0.1  # minutes for MS extraction
MS_TIME_REFRESH_THRESHOLD = 0.02  # minutes; refresh MS data if cache is farther away

# Time windows  
DEFAULT_RT_WINDOW = 0.2  # minutes (half-window, also the minimum deconvolution context)

# RT window buffer for auto-reload feature
# Added to max(loffset, roffset) when calculating minimum RT window
# This provides margin to prevent frequent reloads on minor adjustments
DEFAULT_RT_WINDOW_BUFFER = 0.1  # minutes

# Small margin outside the integration guides when zooming a tile's display window
DISPLAY_RT_WINDOW_MARGIN = 0.02  # minutes


def minimum_extract_rt_window(
    loffset: float,
    roffset: float,
    buffer: float = DEFAULT_RT_WINDOW_BUFFER,
    rt_tolerance: float | None = None,
) -> float:
    # Always cover the deconvolution context floor (DEFAULT_RT_WINDOW), the
    # integration boundaries plus buffer, and any unlabelled rt_tolerance.
    return max(
        DEFAULT_RT_WINDOW,
        max(float(loffset or 0.0), float(roffset or 0.0)) + buffer,
        float(rt_tolerance or 0.0),
    )


def minimum_display_rt_window(
    loffset: float,
    roffset: float,
    margin: float = DISPLAY_RT_WINDOW_MARGIN,
) -> float:
    """Smallest displayed tR half-window that keeps both integration guides in view."""
    return max(float(loffset or 0.0), float(roffset or 0.0)) + margin

# Peak area validation
DEFAULT_MIN_PEAK_HEIGHT_RATIO = 0.005  # Fraction of internal standard reference peak area for minimum peak validation (0.5%)

# ============================================================================
# Performance Constants
# ============================================================================

# Plot rendering
PLOT_MIN_HEIGHT = 200  # Minimum height for plot widgets
