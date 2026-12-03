"""
Excel data export functionality for MANIC.

Exports mass spectrometry data to Excel with 6 worksheets:
1. Raw Values - Direct instrument signals (uncorrected peak areas)
2. Corrected Values - Natural isotope abundance corrected signals
3. Isotope Ratios - Normalized corrected values (sum to 1.0)
4. % Label Incorporation - Percentage of experimental label incorporation
5. Abundances - Absolute metabolite concentrations via internal standard calibration
6. Notes - The analyst's notes on samples, one row each (final sheet)

Uses streaming approach for optimal memory usage and performance.
"""

import logging
import time
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import xlsxwriter

from manic.constants import DEFAULT_MASS_TOLERANCE, DEFAULT_MIN_PEAK_HEIGHT_RATIO
from manic.io.changelog_writer import generate_changelog
from manic.io.data_provider import DataProvider
from manic.io.sample_reader import list_stale_samples
from manic.models.analysis import AnalysisMode
from manic.models.peak_review import get_peak_reviews
from manic.validation.peak_verdict import PeakVerdict
from manic.sheet_generators import (
    abundances as sheet_abundances,
)
from manic.sheet_generators import (
    carbon_enrichment as sheet_carbon_enrichment,
)
from manic.sheet_generators import (
    corrected_values as sheet_corrected_values,
)
from manic.sheet_generators import (
    isotope_ratios as sheet_isotope_ratios,
)
from manic.sheet_generators import (
    label_incorporation as sheet_label_incorporation,
)
from manic.sheet_generators import (
    raw_values as sheet_raw_values,
)
from manic.sheet_generators import notes as sheet_notes
from manic.sheet_generators import unlabelled_results as sheet_unlabelled_results

logger = logging.getLogger(__name__)


class ExportCancelled(Exception):
    pass


def validate_internal_standard_metadata(
    provider: DataProvider, internal_standard_compound: Optional[str]
) -> tuple[bool, list[str]]:
    """Validate internal standard metadata required for calibrated exports.

    Returns:
        (ok, problems)

    Notes:
        The internal standard requires:
        - int_std_amount > 0 (amount added to biological samples)
        - amount_in_std_mix > 0 (concentration in standard mixture / MM files)

        If either field is missing or 0, the export UI can fall back to Peak Area mode.
    """

    if not internal_standard_compound:
        return True, []

    compounds = provider.get_all_compounds()
    intstd_rows = [
        c for c in compounds if c["compound_name"] == internal_standard_compound
    ]

    if not intstd_rows:
        return (
            False,
            [
                (
                    f"Internal standard '{internal_standard_compound}' not found in compound list"
                )
            ],
        )

    intstd_row = intstd_rows[0]

    problems: list[str] = []

    int_std_amount_val = intstd_row["int_std_amount"]
    if int_std_amount_val is None or float(int_std_amount_val) <= 0:
        problems.append("Missing or zero 'int_std_amount'")

    amount_in_std_mix_val = intstd_row["amount_in_std_mix"]
    if amount_in_std_mix_val is None or float(amount_in_std_mix_val) <= 0:
        problems.append("Missing or zero 'amount_in_std_mix'")

    return (len(problems) == 0), problems


class DataExporter:
    """
    Streaming Excel exporter for mass spectrometry data.

    Processes data in small batches to minimize RAM usage while maintaining
    high performance through direct database queries and efficient calculations.
    """

    def __init__(
        self,
        analysis_mode: AnalysisMode | str = AnalysisMode.LABELLED,
    ):
        """Initialize the data exporter."""
        self.analysis_mode = AnalysisMode.coerce(analysis_mode)
        self.internal_standard_compound = None  # Set by UI before export
        self.assumed_mrrf: set = set()
        # Time-based by default (matches app/UI defaults and docs)
        self.use_legacy_integration = False
        # Centralized data provider for DB access and caching. Per-compound
        # deconvolution settings are read from the compounds table during
        # integration, so no global deconvolution state is held here.
        self._provider = DataProvider(
            use_legacy_integration=self.use_legacy_integration,
        )
        # Minimum peak area ratio for validation highlighting
        self.min_peak_area_ratio = DEFAULT_MIN_PEAK_HEIGHT_RATIO
        # Mass tolerance the EICs were extracted with, recorded in the changelog
        self.mass_tolerance = DEFAULT_MASS_TOLERANCE

        # Which isotopologue peak (M+N) to use as the internal standard reference peak
        # across validation + abundance + MRRF. Default is 0 (M0).
        self.internal_standard_reference_isotope = 0

    def _resolve_mm_samples(self, mm_files_field: Optional[str]) -> List[str]:
        """Delegate to provider to resolve MM sample patterns."""
        return self._provider.resolve_mm_samples(mm_files_field)

    def set_internal_standard(self, compound_name: Optional[str]):
        """Set the internal standard compound for abundance calculations."""
        if self.internal_standard_compound != compound_name:
            self.internal_standard_compound = compound_name
            self._invalidate_cache()

    def set_use_legacy_integration(self, use_legacy: bool):
        """Set whether to use legacy MATLAB-compatible unit-spacing integration."""
        if self.use_legacy_integration != use_legacy:
            self.use_legacy_integration = use_legacy
            self._provider.set_use_legacy_integration(use_legacy)
            self._invalidate_cache()

    def set_min_peak_area_ratio(self, ratio: float):
        """Set the minimum peak area ratio for validation highlighting."""
        self.min_peak_area_ratio = ratio

    def set_mass_tolerance(self, mass_tolerance: float) -> None:
        """Set the mass tolerance (Da) recorded in the export changelog."""
        self.mass_tolerance = mass_tolerance

    def set_internal_standard_reference_isotope(self, isotope_index: int) -> None:
        """Set internal standard reference isotopologue (M+N).

        This value is used for:
        - validation threshold reference peak
        - internal standard normalization in Abundances
        - MRRF calculation
        """
        isotope_index_int = int(isotope_index)
        if isotope_index_int < 0:
            isotope_index_int = 0

        if self.internal_standard_reference_isotope != isotope_index_int:
            self.internal_standard_reference_isotope = isotope_index_int
            self._invalidate_cache()

    def _invalidate_cache(self):
        """Invalidate all caches when parameters change."""
        self._provider.invalidate_cache()

    def _compute_validation_data(
        self, samples: List[str], compounds: List[dict]
    ) -> Dict[str, Dict[str, PeakVerdict]]:
        reviews = get_peak_reviews()
        validation_disabled = (
            not self.internal_standard_compound or self.min_peak_area_ratio <= 0
        )
        stale = set(list_stale_samples())

        validation_data = {}
        for sample in samples:
            if sample in stale:
                validation_data[sample] = {
                    compound["compound_name"]: PeakVerdict.STALE for compound in compounds
                }
                continue
            if validation_disabled and not reviews:
                continue
            validation_data[sample] = {}
            for compound in compounds:
                compound_name = compound["compound_name"]
                validation_data[sample][compound_name] = self._provider.peak_verdict(
                    sample,
                    compound_name,
                    self.internal_standard_compound,
                    self.min_peak_area_ratio,
                    internal_standard_isotope_index=self.internal_standard_reference_isotope,
                    reviews=reviews,
                )

        return validation_data

    def _integrate_peak(
        self, intensity_data: np.ndarray, time_data: Optional[np.ndarray] = None
    ) -> float:
        """Delegates to processors.integration.integrate_peak (backward-compatible stub)."""
        from manic.processors.integration import integrate_peak

        return integrate_peak(
            intensity_data, time_data, use_legacy=self.use_legacy_integration
        )

    def _generate_changelog(self, export_filepath: str) -> None:
        """Delegate changelog generation to a separate module."""
        generate_changelog(
            export_filepath,
            internal_standard=self.internal_standard_compound,
            use_legacy_integration=self.use_legacy_integration,
            mass_tolerance=self.mass_tolerance,
            min_peak_area_ratio=self.min_peak_area_ratio,
            analysis_mode=self.analysis_mode,
            assumed_mrrf=self.assumed_mrrf,
        )

    def export_to_excel(
        self,
        filepath: str,
        progress_callback=None,
        use_legacy_integration: Optional[bool] = None,
        include_carbon_enrichment: bool = False,
    ) -> bool:
        """
        Export all data to Excel with multiple worksheets.

        Args:
            filepath: Output Excel file path
            progress_callback: Optional function to report progress (0-100)
            use_legacy_integration: If provided, overrides the integration mode for this export
            include_carbon_enrichment: If True, include the % Carbons Labelled sheet (default: False)

        Returns:
            True if export successful, False otherwise

        Raises:
            Exception: If export fails due to database or file system errors
        """
        workbook = None
        try:
            start_time = time.time()
            logger.info(f"Starting Excel export to {filepath}")
            # Resolve the peak-fitter backend before writing any workbook so a
            # broken frozen bundle fails cleanly instead of leaving an .xlsx
            # without its changelog.
            from manic.processors import rust_fitter

            rust_fitter.backend_name()

            # Optional per-call override of integration mode
            if use_legacy_integration is not None:
                self.use_legacy_integration = use_legacy_integration
                self._provider.set_use_legacy_integration(use_legacy_integration)

            # Progress is split into two bands: data loading (the heavy
            # integration/deconvolution pass) gets the first 30%, and the Excel
            # sheets share the remaining 70%. Sheet writers still emit 0-100, so
            # we remap their values into the 30-100 band.
            def _scaled_callback(lo: int, hi: int):
                if not progress_callback:
                    return None

                def _cb(value):
                    try:
                        v = max(0, min(100, int(value)))
                    except (TypeError, ValueError):
                        v = 0
                    result = progress_callback(int(lo + (v / 100.0) * (hi - lo)))
                    if result is False:
                        raise ExportCancelled()
                    return result

                return _cb

            load_callback = _scaled_callback(0, 30)
            sheet_callback = _scaled_callback(30, 100)

            phase_timings: dict[str, float] = {}

            def _time_phase(name: str, func):
                phase_start = time.time()
                try:
                    return func()
                finally:
                    elapsed = time.time() - phase_start
                    phase_timings[name] = elapsed
                    logger.info("Export phase '%s' completed in %.2fs", name, elapsed)

            # Phase 1 optimization: Pre-load all sample data in bulk
            logger.info("Phase 1 optimization: Pre-loading all sample data...")
            data_load_start = time.time()
            bulk_data = self._provider.load_bulk_sample_data(
                progress_callback=load_callback
            )
            data_load_time = time.time() - data_load_start
            logger.info(
                f"Loaded data for {len(bulk_data)} samples in bulk ({data_load_time:.2f}s)"
            )

            # Compute validation data and effective window summaries once per export
            samples = self._provider.get_all_samples()
            compounds = self._provider.get_all_compounds()
            window_summaries = self._provider.get_compound_window_summaries()
            validation_data = _time_phase(
                "validation",
                lambda: self._compute_validation_data(samples, compounds),
            )

            # Create Excel workbook with optimization settings
            workbook = _time_phase(
                "workbook_create",
                lambda: xlsxwriter.Workbook(
                    filepath,
                    {
                        "constant_memory": True,  # Optimize for low RAM usage
                        "use_zip64": True,  # Handle large files
                    },
                ),
            )

            if self.analysis_mode is AnalysisMode.UNLABELLED:
                _time_phase(
                    "unlabelled_targeted_sheets",
                    lambda: sheet_unlabelled_results.write(
                        workbook,
                        self,
                        sheet_callback,
                        validation_data=validation_data,
                        window_summaries=window_summaries,
                    ),
                )
                _time_phase("sheet_notes", lambda: sheet_notes.write(workbook, self))
                _time_phase("workbook_close", workbook.close)
                if progress_callback:
                    progress_callback(100)
                _time_phase("changelog", lambda: self._generate_changelog(filepath))
                logger.info(
                    "Unlabelled targeted Excel export completed successfully: %s",
                    filepath,
                )
                return True

            # Create all worksheets
            if sheet_callback:
                sheet_callback(0)

            # Sheet 1: Raw Values (16% of work)
            _time_phase(
                "sheet_raw_values",
                lambda: sheet_raw_values.write(
                    workbook,
                    self,
                    sheet_callback,
                    0,
                    16,
                    provider=self._provider,
                    validation_data=validation_data,
                    window_summaries=window_summaries,
                ),
            )

            # Sheet 2: Corrected Values (16% of work)
            _time_phase(
                "sheet_corrected_values",
                lambda: sheet_corrected_values.write(
                    workbook,
                    self,
                    sheet_callback,
                    16,
                    32,
                    provider=self._provider,
                    validation_data=validation_data,
                    window_summaries=window_summaries,
                ),
            )

            # Sheet 3: Isotope Ratios (16% of work)
            _time_phase(
                "sheet_isotope_ratios",
                lambda: sheet_isotope_ratios.write(
                    workbook,
                    self,
                    sheet_callback,
                    32,
                    48,
                    provider=self._provider,
                    validation_data=validation_data,
                    window_summaries=window_summaries,
                ),
            )

            # Sheet 4: % Label Incorporation (16% of work)
            try:
                _time_phase(
                    "sheet_label_incorporation",
                    lambda: sheet_label_incorporation.write(
                        workbook,
                        self,
                        sheet_callback,
                        48,
                        64,
                        provider=self._provider,
                        validation_data=validation_data,
                        window_summaries=window_summaries,
                    ),
                )
            except Exception as e:
                logger.error(f"Error in % Label Incorporation sheet: {e}")
                raise

            # Sheet 5: % Carbons Labelled (Average Enrichment) - optional
            if include_carbon_enrichment:
                try:
                    _time_phase(
                        "sheet_carbon_enrichment",
                        lambda: sheet_carbon_enrichment.write(
                            workbook,
                            self,
                            sheet_callback,
                            64,
                            80,
                            validation_data=validation_data,
                            provider=self._provider,
                            window_summaries=window_summaries,
                        ),
                    )
                except Exception as e:
                    logger.error(f"Error in % Carbons Labelled sheet: {e}")

            # Sheet 6: Abundances (20% of work) - Final sheet for easy access
            # Adjust progress range based on whether carbon enrichment was included
            abundance_start = 80 if include_carbon_enrichment else 64
            _time_phase(
                "sheet_abundances",
                lambda: sheet_abundances.write(
                    workbook,
                    self,
                    sheet_callback,
                    abundance_start,
                    100,
                    provider=self._provider,
                    validation_data=validation_data,
                    window_summaries=window_summaries,
                ),
            )

            # Notes go last, so every other sheet keeps its position.
            _time_phase("sheet_notes", lambda: sheet_notes.write(workbook, self))

            _time_phase("workbook_close", workbook.close)

            if progress_callback:
                progress_callback(100)

            total_time = time.time() - start_time
            logger.info(
                f"Excel export completed successfully: {filepath} ({total_time:.2f}s total)"
            )
            logger.info(
                f"Performance breakdown: Data loading: {data_load_time:.2f}s, Excel writing: {total_time - data_load_time:.2f}s"
            )

            # Generate changelog
            _time_phase("changelog", lambda: self._generate_changelog(filepath))
            logger.info("Export phase timings summary: %s", phase_timings)

            return True

        except ExportCancelled:
            if workbook is not None:
                try:
                    workbook.close()
                except Exception:
                    pass
            try:
                Path(filepath).unlink(missing_ok=True)
            except Exception:
                pass
            logger.info("Excel export cancelled: %s", filepath)
            return False

        except Exception as e:
            logger.error(f"Excel export failed: {str(e)}")
            # Clean up partial file if it exists
            try:
                Path(filepath).unlink(missing_ok=True)
            except Exception as e:
                pass
            raise

    def _export_raw_values_sheet(
        self, workbook, progress_callback, start_progress, end_progress
    ):
        """
        Export Raw Values sheet - direct instrument signals (uncorrected peak areas).
        """
        from manic.sheet_generators import raw_values as _sheet_raw

        return _sheet_raw.write(
            workbook, self, progress_callback, start_progress, end_progress
        )

    def _export_corrected_values_sheet(
        self, workbook, progress_callback, start_progress, end_progress
    ):
        """
        Export Corrected Values sheet - natural isotope abundance corrected signals.
        """
        from manic.sheet_generators import corrected_values as _sheet_corrected

        return _sheet_corrected.write(
            workbook, self, progress_callback, start_progress, end_progress
        )

    def _export_isotope_ratios_sheet(
        self, workbook, progress_callback, start_progress, end_progress
    ):
        """
        Export Isotope Ratios sheet - normalized corrected values (sum to 1.0).
        """
        from manic.sheet_generators import isotope_ratios as _sheet_iso

        return _sheet_iso.write(
            workbook, self, progress_callback, start_progress, end_progress
        )

    def _export_abundances_sheet(
        self, workbook, progress_callback, start_progress, end_progress
    ):
        """
        Export Abundances sheet - absolute metabolite concentrations.
        """
        from manic.sheet_generators import abundances as _sheet_abund

        return _sheet_abund.write(
            workbook, self, progress_callback, start_progress, end_progress
        )

    def _export_label_incorporation_sheet(
        self, workbook, progress_callback, start_progress, end_progress
    ):
        """
        Export % Label Incorporation sheet - percentage of experimental label incorporation.
        """
        from manic.sheet_generators import label_incorporation as _sheet_label

        return _sheet_label.write(
            workbook, self, progress_callback, start_progress, end_progress
        )

    def _calculate_background_ratios(self, compounds) -> Dict[str, float]:
        """Delegate to provider for cached background ratio calculation."""
        return self._provider.get_background_ratios(compounds)

    def _calculate_mrrf_values(
        self,
        compounds,
        internal_standard_compound: Optional[str],
        assumed=None,
    ) -> Dict[str, float]:
        """Delegate to provider for cached MRRF calculation."""
        if not internal_standard_compound:
            return {}
        return self._provider.get_mrrf_values(
            compounds,
            internal_standard_compound,
            internal_standard_isotope_index=self.internal_standard_reference_isotope,
            assumed=assumed,
        )

    def _calculate_peak_areas(
        self,
        time_data: np.ndarray,
        intensity_data: np.ndarray,
        label_atoms: int,
        retention_time: Optional[float] = None,
        loffset: Optional[float] = None,
        roffset: Optional[float] = None,
    ) -> List[float]:
        """Delegates to processors.integration.calculate_peak_areas (backward-compatible stub)."""
        from manic.processors.integration import calculate_peak_areas as _calc

        return _calc(
            time_data,
            intensity_data,
            label_atoms,
            retention_time,
            loffset,
            roffset,
            use_legacy=self.use_legacy_integration,
        )

    def _get_total_sample_count(self) -> int:
        """Get total number of active samples for progress calculation."""
        return self._provider.get_total_sample_count()

    def _load_bulk_sample_data(self) -> Dict[str, Dict[str, List[float]]]:
        """Load bulk sample data using provider for caching."""
        return self._provider.load_bulk_sample_data()

    def _get_sample_raw_data(self, sample_name: str) -> Dict[str, List[float]]:
        """
        Get integrated raw EIC data for all compounds in a sample.
        """
        return self._provider.get_sample_raw_data(sample_name)

    def _get_sample_corrected_data(self, sample_name: str) -> Dict[str, List[float]]:
        """
        Get integrated EIC data for all compounds in a sample.
        """
        # Use bulk data loading for better performance
        return self._provider.get_sample_corrected_data(sample_name)
