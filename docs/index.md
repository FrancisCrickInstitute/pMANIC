# MANIC Documentation

**MANIC** (Mass Analysis & Natural Isotope Correction) is a desktop
application for processing and analysing isotopically labelled GC-MS data. It
extracts ion chromatograms from ANDI/AIA NetCDF files, corrects for natural
isotope abundance, validates peak quality, and calculates metabolite
abundances.

![MANIC in labelled mode](_assets/screenshots/main_labelled.png)

## User guides

- [Quick Start](00_quick_start.md) — load a compound list and CDF folder, try
  the demo dataset, review peaks, and export.
- [User Guide](01_user_guide.md) — the primary manual for the labelled
  workflow.
- [Unlabelled Targeted Analysis](Unlabelled_Targeted_Analysis.md) — Q and
  qualifier ions, compound lists, identity QC, review UI, and exports.
- [Understanding the Output](Workflow_Data_Interpretation.md) — how to
  interpret the exported workbook.
- [Process External Data](Workflow_Process_External_Data.md) — re-process
  results files without raw CDF data.

## Technical reference

- [Natural Isotope Correction](Reference_Natural_Isotope_Correction.md) —
  matrix-based correction algorithm.
- [Integration Methods](Reference_Integration_Methods.md) — time-based and
  legacy unit-spacing integration.
- [Baseline Correction](Reference_Baseline_Correction.md) — linear baseline
  subtraction.
- [Chromatographic Peak Deconvolution](Reference_Chromatographic_Peak_Deconvolution.md)
  — separating overlapping peaks before integration.
- [Abundance Calculation](Reference_Abundance_Calculation.md) — metabolite
  response ratio factor calculations.
- [Peak Validation](Reference_Peak_Validation.md) — automatic peak quality
  indicators.
- [Mass Tolerance](Reference_Mass_Tolerance.md) — asymmetric mass binning.
- [Label Incorporation and Carbon Enrichment](Reference_Label_Incorporation_Carbon_Enrichment.md)
  — fractional carbon contribution formulas.

For installation, release notes, and source code, see the
[GitHub repository](https://github.com/FrancisCrickInstitute/pMANIC).
