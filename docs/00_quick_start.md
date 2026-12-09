# Quick Start

![Choose Analysis Mode dialog](_assets/screenshots/mode_chooser.png)

1. In **Choose Analysis Mode**, click **Labelled** or **Unlabelled**. The mode is fixed for the session.
2. Choose **File → Load Compounds/Parameter List** and select your spreadsheet. Need a starter file? Choose **File → Save Compound List Template...** to write an `.xlsx` template for the current mode.
3. Choose **File → Load Raw Data (CDF)** and select the folder of ANDI/AIA NetCDF files.
4. In **Check your data setup**, confirm the internal standard and the matched MM files (standard mixture). Click **Continue**, or **Apply** if you picked a different internal standard. To fix an MM pattern, see [Configure Internal Standard](01_user_guide.md#step-3-configure-internal-standard).
5. Select a compound and check each sample's plot.
6. For a plot with a **Below threshold** badge, click it, then press **A** to accept the peak or **B** to mark it bad. The **Review** menu and the plot's right-click menu hold the same commands. See [Review Integration](01_user_guide.md#step-4-review-integration).
7. Choose **File → Export Data...**, confirm the integration method and save the workbook. [Export Results](01_user_guide.md#step-5-export-results) explains the options.

## Try the built-in demo

If you have no CDF files to hand, choose **File → Load Demo Dataset** (or click **Try demo dataset** on an empty start screen with no recent files). MANIC generates a small four-sample, four-compound synthetic dataset for the active mode and loads it through the normal import flow. Every sample and compound includes "Demo" in its name so synthetic data cannot be confused with real lab runs. Choose **Demo scyllo-Inositol (standard)** as the internal standard in **Check your data setup** to see calibrated abundances and Below-threshold review badges.

![The plot grid after review: one peak Accepted, one Marked bad](_assets/screenshots/review_selected.png)

## Review from the keyboard

A, B and N work anywhere in the window except in a text field. The other keys in this table act on the grid, so click a plot first. On macOS, press ⌘ where these tables say Ctrl.

| Key | Action |
| --- | --- |
| Arrow keys | Move the focus to the next plot |
| Space | Select or deselect the focused plot |
| Return | Inspect the focused plot (same as double-click) |
| Esc | Deselect all plots |
| Ctrl+A | Select all plots |
| A | Accept a Below threshold peak, or clear the acceptance |
| B | Mark the peak as bad, or clear the mark |
| N and Shift+N | Select the next or previous plot that still needs review: it has a badge and is neither Accepted nor Marked bad |

With plots selected, the **Review** commands and the A and B keys act on the whole selection, and the menu names the count, for example **Mark 3 Peaks as Bad**.

Other shortcuts:

| Key | Action |
| --- | --- |
| Ctrl+[ and Ctrl+] | Previous and next compound |
| Ctrl+F | Find a compound |
| Ctrl+Return | **Apply** the Peak window, while one of its fields has focus |
| Ctrl+Shift+B | Turn **Baseline Correction** on or off |
| Ctrl+Shift+Y | Turn **Shared Y** (**View → Shared Y-Scale**) on or off |
| Ctrl+Shift+P | Turn **Scale to peak** (**View → Scale to Selected Peak**) on or off |
| Ctrl+Alt+S | **View → Show Sidebar** |
| Ctrl+Alt+R | **View → Show Summary** |

No CDF files? **Rebuild an export without CDF files…** on the labelled start screen (**File → Process External Data...**) rebuilds a labelled export from an old Raw Values workbook.

For the labelled workflow, see [User Guide](01_user_guide.md).
For targeted profiling, see [Unlabelled Targeted Analysis](Unlabelled_Targeted_Analysis.md).
