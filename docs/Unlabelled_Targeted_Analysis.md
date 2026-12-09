# Unlabelled Targeted Analysis

This guide explains MANIC's **unlabelled** (targeted) mode: the science behind
quantifier and qualifier ions, how to prepare a compound list, how to review
results in the application, and how to interpret the Excel export.

Use this mode for targeted GC-MS profiling of known compounds when you are
**not** performing stable-isotope tracing. For isotope-tracing workflows, use
**labelled** mode instead.

---

## 1. What this mode is for

In unlabelled mode MANIC answers two questions for each target compound in each
sample:

1. **How much signal is there?** Quantified from one chosen ion (the Q ion).
2. **Is that signal consistent with the intended compound?** Checked with
   retention time and one or more qualifier ions.

It does **not**:

- extract consecutive isotopologue channels (M+0, M+1, …)
- apply natural-abundance correction
- calculate % label incorporation or carbon enrichment
- claim library-spectrum identification

Identity checks here are **supporting evidence**. They do not replace a spectral
library match when that is required by your laboratory practice or regulatory
context.

---

## 2. The science in plain language

### Electron-ionization fragments

In GC-MS with electron ionization (EI), a molecule breaks into charged fragments.
Each fragment has a characteristic mass-to-charge ratio (*m/z*). A pure compound
produces a reproducible **fragmentation fingerprint**: the same ions, in roughly
the same relative abundances, every time it is measured under the same
conditions.

### Quantifier ion (Q ion)

The **Q ion** is the fragment you choose to **measure amount**.

Good Q ions are usually:

- intense (good signal-to-noise)
- specific enough for the chromatographic context
- free of strong co-eluting interference at that *m/z*

In MANIC, the **reported peak area and any semi-quantitative amount come from
the Q ion alone**. Qualifier ions never add to the quantified response.

### Qualifier ions

Qualifier ions are secondary fragments used to **support identity**.

Because fragmentation is characteristic, the ratio

\[
\frac{\text{area of qualifier ion}}{\text{area of Q ion}}
\]

should stay close to a reference value for that compound under the method. If a
co-eluting interference contributes to one channel but not the other, the ratio
drifts and MANIC flags the result for review.

MANIC accepts one or two qualifier ions. Old MANIC required two; pythonMANIC requires at
least one.

### Retention time

Chromatographic retention time (RT) is a second, independent identity check.
MANIC compares the **observed Q-ion apex** inside the integration window with
the **current tR**, the same value used to centre the window. Changing tR
updates integration and identity QC together, as in labelled mode. Reset
restores the compound-list default.

### Why labelled mode does not use qualifier ions

In labelled mode the channels are consecutive isotopologues of the **same**
fragment (M+0, M+1, …). Their relative areas are the biological labelling
signal, not a fixed chemical fingerprint. Identity is carried by the
experimental design (known targets / standards) and by the isotopologue envelope
itself. Applying Q/qualifier ratio logic there would confuse biology with identity QC.

### Chromatographic deconvolution (level 4 by default)

Unlabelled compounds are imported with `deconvolution_level = 4`, the same
default as labelled mode. The setting is per compound and applies to every
sample of that compound. Compounds already in a session keep the level they
were imported with until you change it or re-import the list.

You can change the level per compound (or apply the same settings to every
compound) from **Settings → Deconvolution**. The same
independent-per-ion engine used in labelled mode then fits each Q and qualifier EIC on
its own. Channels do not share an elution shape. A joint shared-shape fit on
Q/qualifier would still be wrong: those ions are different EI fragments, and qualifier/Q
identity QC needs independent areas.

When deconvolution is on for a compound:

- If every non-empty Q and qualifier ion in that sample fitted, amount and qualifier/Q both use the
  model areas. Amount is still the Q-ion area alone.
- If any non-empty Q or qualifier ion failed to fit, every non-empty ion of that
  compound/sample uses the raw in-window scans for amount and qualifier/Q. Empty ions
  stay at area 0. That keeps qualifier/Q as one kind of measurement (never a model area
  divided by a scan trapezoid). The tile still draws a curve for each ion that
  fitted.
- Observed RT and the detail-dialog mass spectrum stay on the **raw Q apex**
  inside the window. Areas may be modelled; the apex is not switched to the
  fitted centre.

Imported expected qualifier/Q ratios are almost always measured on raw-window areas.
Enabling deconvolution can move observed ratios even when every non-empty ion fitted,
because an isolated-component integral is not the same number as the
full-window trapezoid. Remeasure expected ratios and tolerances on standards
with the same deconvolution setting before relying on automated identity QC.

Natural-isotope correction is not applied. Q and qualifier ions are diagnostic ions, not
an isotopologue envelope. See
[Chromatographic Peak Deconvolution](Reference_Chromatographic_Peak_Deconvolution.md).

---

## 3. Choosing a mode

When MANIC starts, you choose **Labelled** or **Unlabelled**. The mode is fixed
for that analysis session so the same ion signals cannot be interpreted under
two scientific models.

To switch modes later:

1. **File → New Analysis Session...**
2. Confirm that the current session will be cleared
3. Choose the new mode

If you load a compound list written for the other workflow, MANIC sniffs the
headers and offers to start a matching session instead of misinterpreting the
file.

The window title always shows the active mode
(e.g. `MANIC v… Unlabelled analysis`).

---

## 4. Compound list format

Prepare an Excel (`.xlsx`, `.xls`) or CSV (`.csv`) file, or choose **File → Save Compound List Template...** inside an Unlabelled session to generate a ready-to-edit `.xlsx` starter workbook with every required header and four example rows. Write `QualifierIon1` / `QualifierIon2`. `ValIon1` / `ValIon2` still import with no prompt. Headers are case-insensitive and ignore spaces or underscores (`QIon`, `q_ion`, and `quant_ion` are treated the same after normalisation).

### Columns

| Column | Accepted aliases | Meaning |
| :--- | :--- | :--- |
| `name` | | Unique compound identifier |
| `tR` | | Default retention time (minutes); Apply can override this per sample |
| `lOffset` | | Left integration half-window (minutes) from tR |
| `rOffset` | | Right integration half-window (minutes) from tR |
| `QIon` | `quant_ion` | Quantifier *m/z* |
| `QualifierIon1` | `ValIon1`, `qualifier_ion_1` | First qualifier *m/z* |
| `QualifierIon2` | `ValIon2`, `qualifier_ion_2` | Second qualifier *m/z* |
| `Qualifier 1 Ratio` | | Expected qualifier-1/Q area ratio |
| `Qualifier 1 Tolerance` | | Fractional tolerance on that ratio (e.g. `0.30` = ±30%) |
| `Qualifier 2 Ratio` | | Expected qualifier-2/Q area ratio |
| `Qualifier 2 Tolerance` | | Fractional tolerance on qualifier-2/Q |

MANIC still imports a list that omits ratios, tolerances or the second qualifier, but identity QC then reports `No qualifiers` / `Partial` for those compounds. Tolerances can be changed later in **Settings → Qualifier ratios**. A tolerance of `0` means the ratio must match exactly. Clear the field to remove a tolerance.

### Additional columns

| Column | Accepted aliases | Meaning |
| :--- | :--- | :--- |
| `tR Window` | `tR_Window` | Extract half-width and RT identity tolerance (minutes). If omitted, defaults to `max(lOffset, rOffset)`. A value narrower than `max(0.20, max(lOffset, rOffset) + DEFAULT_RT_WINDOW_BUFFER)` is raised to that floor when EICs are extracted. |
| `Amount in StdMix` | | Concentration of the compound in the standard mixture (for semi-quant) |
| `Int Std amount` | | Amount of internal standard added to samples. Right-click the compound and choose **Select as Internal Standard**. |
| `MM Files` | | Pattern that matches MM files (standard mixture). Wildcards allowed, e.g. `*_MM_*`. |

After you load CDF files, the **Check your data setup** dialog lists each compound's `MM Files` pattern and how many sample files it matched. A pattern that matches no files will produce empty calibration data at export. Run the same check later from **Help → Check Data Setup...**. To change the pattern of a compound already in the list, edit the `MM Files` cell in the compound list file, choose **File → Clear Session**, then load the list and the raw data again. Clear Session also removes the internal standard, integration changes, peak reviews, curve-fit choices and any compounds added with **Add Compound**.

### Minimal example

```csv
name,tR,lOffset,rOffset,QIon,QualifierIon1,Qualifier 1 Ratio,Qualifier 1 Tolerance,tR Window
Citrate 4TMS,12.40,0.12,0.12,273,147,0.42,0.25,0.22
```

Provide two qualifier ions, each with an expected ratio and tolerance, so
identity QC can report Validated. `ValIon2` is still accepted as an alias for
`QualifierIon2`. A list that omits the second qualifier, a ratio, or a
tolerance still imports; those compounds then report **No qualifiers** or
**Partial** instead of Validated.

### Scientific constraints enforced on import

- Exactly one Q ion and at least one qualifier ion
- All ion *m/z* values must be positive and distinct
- Ions must resolve to **distinct nominal mass bins** (extraction matches on
  integer *m/z*; e.g. 217.1 and 217.4 are not allowed together)
- Expected ratios, ratio tolerances, the tR window and standard amounts cannot be
  negative (a tolerance of 0 means an exact match)

### Choosing expected ratios and tolerances

Typical practice:

1. Measure qualifier/Q area ratios across several clean injections of standards or
   well-characterised samples.
2. Use a robust central value (e.g. median) as `Qualifier N Ratio`.
3. Set `Qualifier N Tolerance` as a **fraction of the expected ratio**.
    MANIC accepts a ratio if

    \[
    |\text{observed} - \text{expected}| \le
    \begin{cases}
    \text{tolerance} & \text{if expected} = 0 \\
    |\text{expected}| \times \text{tolerance} & \text{otherwise}
    \end{cases}
    \]

    Example: expected `0.40`, tolerance `0.25` → allowed range
    \(0.40 \pm 0.10\) i.e. 0.30 to 0.50.

Regulatory guidance for pesticide residues often cites relative ion-ratio
tolerances around ±30%; many metabolomics methods use similar or wider windows
depending on matrix and instrument stability. Choose values that reflect *your*
method, not a universal constant.

Repository helper scripts under `scripts/` can build and calibrate draft lists
from CDF data for testing; laboratory methods should still be curated by an
analyst.

---

## 5. End-to-end workflow

### Step A. Start an unlabelled session

Launch MANIC (or use **File → New Analysis Session...**) and choose
**Unlabelled**.

To try unlabelled mode without your own CDF files, choose **File → Load Demo Dataset** in an empty session (or click **Try demo dataset** on the start screen when no recent files exist). MANIC generates four synthetic CDF files (`Demo_MM_01`, `Demo_Control_01`, `Demo_Treated_01`, `Demo_Treated_02`) and four synthetic compounds (`Demo scyllo-Inositol (standard)`, `Demo Lactate`, `Demo Alanine (doublet)` for deconvolution, and `Demo Succinate (QC fail)` with a failing qualifier ratio in `Demo_Treated_01` and a below-threshold peak in `Demo_Treated_02`). Choose **Demo scyllo-Inositol (standard)** in **Check your data setup** to see both calibrated abundances and Identity QC statuses.

### Step B. Load the compound list

**File → Load Compounds/Parameter List** and select a list with `QIon` and
`QualifierIon1`. Lists that still use `ValIon1` / `ValIon2` load without a
prompt. New lists should use the qualifier names.

Verification:

- The **Compound list** row at the top of the sidebar shows a green check
- The **Compounds** list populates
- Selecting a compound shows its Q/qualifier *m/z* in the legend above the plots

### Step C. Load raw CDF data

**File → Load Raw Data (CDF)** and select the **folder** containing NetCDF
(`.cdf`) files. Convert vendor mass-spec files to CDF in
[OpenChrom](https://www.openchrom.net/) first.

MANIC extracts one multi-channel EIC per compound per sample: channel 0 is the
Q ion, subsequent channels are qualifier ions in ordinal order. The extraction window
is at least the compound's `tR Window`, and is widened if needed so configured
`lOffset` / `rOffset` are not clipped. A compound gets the same window whether it
came from the compound list or from **Add Compound**.

Natural-abundance correction is **not** applied in this mode.

### Step D. Review compounds

![Unlabelled mode: quantifier and qualifier traces per sample, with QC fail and Not detected badges and the Identity chart](_assets/screenshots/main_unlabelled.png)

1. Select a compound and the samples of interest.
2. Inspect the EIC tiles and the **Identity** chart in the **Summary** panel on the right.
3. Adjust tR or offsets in the **Peak window** section where peaks have
   drifted, then click **Apply**.
4. Choose **View → Shared Y-Scale** if you want one intensity scale across all
   sample tiles. Off: each tile autoscales to its own tallest peak.

### Step E. Export

Export the Excel workbook when review is complete. Unlabelled sessions write
Raw Values and Abundances in the labelled matrix layout, plus Qualifier QC
(see [§8](#8-excel-export)).

---

## 6. Integration semantics

Two times appear in the UI. They use the same tR that labelled mode uses.

| Concept | Source | Role |
| :--- | :--- | :--- |
| **tR** | Compound list, then any per-sample override you Apply | Centre of the integration window and expected RT for identity QC |
| **Observed Q apex** | Maximum of the Q-ion trace inside the window, if it is not on the first or last scan | Measured peak position |

Integration boundaries are:

\[
[\mathrm{tR} - \text{lOffset},\;
 \mathrm{tR} + \text{rOffset}]
\]

Changing tR moves the window and the identity target together. The RT check
compares **observed Q apex** with the **current tR**, using `tR Window` (or
the default above) as tolerance:

\[
\Delta\mathrm{RT} = \mathrm{RT}_{\text{observed}} - \mathrm{tR}
\]

passes when \(|\Delta\mathrm{RT}| \le \mathrm{RT\ tolerance}\). A maximum on the
first or last scan of the window is the slope of a peak outside the window, not
an apex. MANIC then reports no observed Q apex and the RT check fails. Reset
restores the compound-list tR.

---

## 7. Identity QC statuses

![Identity chart enlarged: one row per sample, one column per qualifier](_assets/screenshots/identity_popup.png)

For each sample × compound, MANIC assesses:

1. Is the Q ion detected above the assessment floor?
2. If RT references are configured: does \(\Delta\mathrm{RT}\) pass?
3. For each qualifier ion with both expected ratio and tolerance: does the observed
   qualifier/Q ratio pass?

These layers use different words. Do not mix them.

**Identity chart** (one cell per qualifier the method has):

| Cell | Meaning |
| :--- | :--- |
| **Validated** (✓) | That qualifier's ratio check passed. |
| **Failed** (✕) | That qualifier's ratio check failed. |
| **Not assessed** (?) | Q was not detected, or the expected ratio or tolerance is missing. |
| **Unavailable** (n/a) | Identity could not be computed for that qualifier (missing EIC or compound data). |

The enlarged chart's legend groups the grey cells under **Not assessed**.

The **Qualifier QC** Excel sheet shades the same per-qualifier result on each observed ratio: red for Failed, grey for Not assessed or Unavailable, no shading for Validated. Its **Outcome** column uses **Pass**, **Partial**, **Fail**, **Not detected**, and **No qualifiers**. Those words are not Identity chart statuses.

The Identity chart encodes **qualifier/Q only**. Check the Q peak against the tR
line on its tile.

Hover a cell for expected ratio, tolerance, and observed ratio. Click a cell to
highlight that sample's plot. Click the expand button (↗) or double-click to
enlarge the chart.

A tile carries a badge when identity QC needs attention: **QC partial** (amber),
**QC fail** (red), **tR off** (red) when the Q-ion apex is outside the retention-time
tolerance, or **Not detected** (grey) when the Q peak is missing. A clean pass has
no badge. Hover the badge for the reasons; the Identity chart shows the
per-qualifier detail. Peak-area validation against an internal standard (the light red
**Below threshold** badge, when enabled) remains a separate check and uses
**Q-ion area only**.

---

## 8. Excel export

Unlabelled exports keep the labelled matrix layout for the two sheets that
still make scientific sense, then add Qualifier QC and Notes.

### Raw Values

Matrix of Q-ion areas only (`Compound Name`, `Mass`, `tR (median)`, `tR (min to max)`). There is no
isotope row and no qualifier-ion columns. `Mass` is the Q *m/z*. The two tR rows report the set
integration-window centres across active samples, not observed peak apexes. When every active sample
shares the same set tR, the range row holds that single number.

### Abundances

Same Q-only matrix (`Compound Name`, `Mass`, `tR (median)`, `tR (min to max)`), plus a Units row. With an internal standard this is the
single-point calibrated amount (or a relative value when `Amount in StdMix`
is missing). Without an IS the units row says `Peak Area`. There is no
isotope row: unlabelled amount is not a sum of isotopologues.

Semi-quantitative amounts are **not** multi-point calibration-curve results.

There is no Corrected Values, Isotope Ratio, or label-incorporation sheet.
Those describe an isotopologue envelope that this mode does not have.

### Qualifier QC

Qualifier-ion ratios in the Raw Values matrix layout: one row per sample and one
block of columns per compound, with an empty column between compounds. Header
rows give the compound name, the ion (`Quant`, `Qual 1`, `Qual 2`), its m/z, the
qualifier's fractional tolerance (0.25 = ±25%), and what the column holds. The
header rows and sample names stay in view while you scroll.

![The Qualifier QC sheet in Excel: three compounds, each with its areas, ratios and a coloured Outcome column](_assets/screenshots/qualifier_qc_sheet.png)

| Column | Holds |
| :--- | :--- |
| **Quant** / Area | Raw Q-ion area |
| **Qual n** / Area | Raw qualifier-ion area |
| **Qual n** / Obs ratio | Qualifier area / Q area for that sample |
| **Qual n** / Exp ratio | Expected ratio from the compound list |
| Outcome | The result for the compound in that sample, from all its qualifiers |

Each observed ratio is shaded by its own result:

| Shading | Meaning |
| :--- | :--- |
| None | The ratio is within tolerance |
| Light red | The ratio is outside tolerance |
| Light grey | Not assessed: Q was not detected, or the expected ratio or tolerance is missing |

The Outcome cell closes each compound block:

| Outcome | Meaning | Cell colour |
| :--- | :--- | :--- |
| **Pass** | Every qualifier ratio check passed | Light green |
| **Partial** | At least one qualifier passed and at least one did not | Light amber |
| **Fail** | Qualifier ratios were scored and none passed | Light red |
| **Not detected** | Q ion was not found, so no ratio could be assessed | Light grey |
| **No qualifiers** | No scored qualifier ratio (missing ratio/tolerance, or no qualifier ions) | Light grey |

Identity status stays in the app chart, not the workbook.

A session changelog is also written. For unlabelled mode it records Q/qualifier ion
definitions, tR window, Amount in StdMix, MM Files, and baseline, and it
states how to read the sheets: Raw Values and Abundances are Q-only
(Peak Area / nmol / Relative), qualifier-ion raw areas sit on Qualifier QC,
observed RT is the raw Q apex, a failed non-empty ion fit forces raw-window
areas for every non-empty ion of that compound/sample, empty ions stay at
area 0, and composite identity status stays in the Identity chart.

### Notes

The last sheet lists your sample notes, one row per note, with the columns
`Compound`, `Sample` and `Note`. It has its header row even with no notes.
See [Sample notes](01_user_guide.md#sample-notes).

### Exporting the compound list

**File → Export Compound List...** writes active compounds to an `.xlsx` workbook
with the unlabelled columns (`QIon`, `QualifierIon1`/`QualifierIon2` with expected
ratios and tolerances, `tR Window`, and the shared metadata columns) so it can be
re-imported into a new unlabelled session. `tR`, `lOffset`, and `rOffset` are written
as the median across active samples; where samples differ, the result dialogue names
each compound with its range, for example `tR 7.09 - 7.14`. Baseline correction, deconvolution settings,
and per-sample settings are not included in a compound list and are kept by
**File → Export Session...**.

---

## 9. Reading the plots

### Main grid (sample tiles)

Typical guide lines:

| Guide | Appearance | Meaning |
| :--- | :--- | :--- |
| tR | Black | Centre of the integration window and identity expected RT |
| Left / right offsets | Blue dashed | Integration boundaries |

Trace colours follow the shared channel palette (Q is the first colour; qualifier 1 is
typically the second). Observed Q apex is used for the mass spectrum and
export; it is not drawn on the tiles.

If deconvolution is on, each Q or qualifier ion that fitted is drawn as a smooth
curve over a faint raw EIC. Ions that failed to fit stay as raw scan traces
on that tile. Empty ions remain only in the faint raw context. Labelled mode
still waits until every non-empty ion of the sample fitted before drawing
curves.

The channel legend above the grid names each Q/qualifier *m/z*.

### Detail dialog

Right-click a tile for the detail view:

- EIC with the same tR / offset guides
- TIC (when available)
- Mass spectrum taken at the **observed Q apex** when available (otherwise at
  tR)

---

## 10. Practical review checklist

1. **Validated**. Spot-check a few. Confirm the Q peak sits on the tR line
   and qualifier traces share the same apex shape. The Identity chart does not
   check tR.
2. **Failed**, or a **QC fail**, **QC partial** or **tR off** badge. Hover the badge
   for the reasons. A **tR off** sample often needs a shifted tR so the window
   covers the peak.
   Ratio failures often indicate co-elution, wrong qualifier ion, or an outdated
   expected ratio.
3. **Not detected**. Confirm absence vs. window missed the peak vs.
   wrong Q *m/z*.
5. Before trusting amounts, confirm the internal standard, `MM Files`
   patterns, and the **Units** row of the Abundances sheet (nmol, Relative or
   Peak Area).

---

## 11. Unlabelled vs labelled vs old MANIC

| Topic | Unlabelled (this mode) | Labelled | Old MANIC Gv3 (historical) |
| :--- | :--- | :--- | :--- |
| Channels | Q + qualifier diagnostic ions | M+0…M+n isotopologues | Q + ValIon1 + ValIon2 |
| Quantification | Q-ion area only | Sum / distribution across isotopologues | Q (+ visual qualifier overlay) |
| Identity | RT + qualifier/Q ratios | Envelope / experimental design | Visual qualifier scaling; no automated ratio QC |
| Natural-abundance correction | Off | On | N/A for Gv3 unlabelled |
| Deconvolution | Level 4 by default; independent Q/qualifier fits | Level 4 by default | N/A |
| Export | Raw Values + Abundances (labelled layout), plus Qualifier QC | Isotope-tracing sheets | Legacy MATLAB exports |

Old MANIC Gv3 lists (exactly
`name, tR, lOffset, rOffset, QIon, ValIon1, ValIon2, tR_Window`) still import.
New lists should use `QualifierIon1` / `QualifierIon2`. Ratio columns can be
added to enable automated identity QC that old MANIC did not perform.

---

## 12. Limitations (read before publishing numbers)

- Identity QC supports identification; it does **not** replace library matching
  when your SOP requires it.
- Fixed-window integration assumes the peak lies inside
  centre ± offsets. Large RT drift needs per-sample centre adjustment.
- Co-elution that affects Q and qualifier ions proportionally can still pass ratio checks.
  Visual review of shapes remains important.
- Imported expected qualifier/Q ratios are usually raw-window values. Turning
  deconvolution on can move observed ratios even when every non-empty ion fitted;
  remeasure expected ratios and tolerances on standards with the same setting.
- Semi-quantitative amounts use a single-point response factor (or an assumed
  factor of 1.0). They are estimates unless independently validated.
- Mode is session-scoped: do not mix labelled and unlabelled interpretation of
  the same raw channels in one session.

---

## Related documentation

- [User Guide](01_user_guide.md). General application workflow. Labelled-oriented steps still apply for CDF import mechanics.
- [Peak Validation](Reference_Peak_Validation.md). Internal-standard height checks. Unlabelled uses Q-ion area.
- [Integration Methods](Reference_Integration_Methods.md). Time-based vs legacy unit-spacing integration.
- [Baseline Correction](Reference_Baseline_Correction.md). Optional linear baseline subtraction.
- [Chromatographic Peak Deconvolution](Reference_Chromatographic_Peak_Deconvolution.md). Independent per-ion fitting and the all-or-nothing fallback.
- [Mass Tolerance](Reference_Mass_Tolerance.md). How *m/z* values are binned on import.
