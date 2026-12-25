# Benchmarking

The `bench/` suite answers one question: did a code change make MANIC faster or slower on the paths a user waits on? It times the real application code, headless, on synthetic GC-MS data, and stores the numbers so two runs can be compared. Correctness is the job of `tests/`; the bench only asserts cheap invariants (row counts, tile counts, finite areas) so a broken optimisation cannot post a good time.

## Quick start

```bash
uv sync                                                # once per machine
uv run pytest bench --benchmark-autosave               # baseline; note its 4-digit id
# ...change code...
uv run pytest bench --benchmark-compare=0001 --benchmark-compare-fail=median:10%
```

Replace `0001` with the id printed by the baseline run. The candidate is not
autosaved, so repeated candidate runs keep comparing with that fixed baseline.
The first run generates `testdata/bench/` (two datasets, ~36 s) and builds one
populated database per dataset under `bench/cache/` (~20 s). Both are
gitignored and reused only while their complete inputs remain unchanged.
`--benchmark-compare-fail=median:10%` fails when any stage is more than 10 %
slower.

## Outputs

Every run produces a terminal table and plots. Saved runs produce a third
artifact:

1. **A table in the terminal**, one section per stage and dataset. Navigation has one row per target compound. With `--benchmark-compare` each row appears twice, the saved run tagged with its 4-digit id and the current run tagged `NOW`.
2. **A JSON file when `--benchmark-autosave` is passed** in `.benchmarks/<platform>/`, named `<id>_<git sha>_<timestamp>.json`, holding every timing plus machine, workload, and commit info. This is the run history. Always select its id explicitly when comparing.
3. **A plot per stage** in `.benchmarks/plots/run-<stage>.svg`. With `--benchmark-compare` the baseline sits beside the current run; `plot_next` labels every target separately. Open them in a browser or the editor. They are overwritten each run; copy them if you want to keep one.

## Reference results

The bench times code. `bench/reference/` records what the code computes, so a change to any exported number is seen and has a history.

- `labelled.tsv` and `unlabelled.tsv` hold every cell of the full Excel export of the two bench datasets: about 98,000 numbers.
- `HISTORY.md` has one entry per pull request that changed them, with the reason and the size of the change on each sheet.

```bash
uv run python bench/reference.py check                          # does the code still give these results?
uv run python bench/reference.py update --pr 281 --why "..."    # this pull request means to change them
```

`check` fails when a number moved by more than 0.05%, or when any text or cell appeared or disappeared. The tolerance is there because the same code gives slightly different fits on another machine: a GitHub macOS runner differed from the machine that made the reference in 22 of 52,569 numbers, by 0.004% at most. The pre-push hook in `.githooks/` runs the check before every push; GitHub does not run it. A pull request that changes results on purpose runs `update` and commits the two files and the new history entry, so the reviewer sees how much moved. The comparison uses the bench datasets only; a change that real data would show and these do not is not caught.

When the check fails on your push:

1. Read the table it prints. Each sheet shows how many numbers changed, the typical change and the largest.
2. If you meant to change results, run `update`. Give `--why` one sentence a scientist can read, and commit `labelled.tsv`, `unlabelled.tsv` and `HISTORY.md` with the code.
3. If you did not, the change has a side effect. `git diff` after a local `update` shows which cells moved; discard that diff once you have found the cause.
4. If the pull request touches no calculation and only a few numbers moved by less than 0.05%, your machine's maths library differs from the one that made the reference. Run `update` on your machine's output or raise `RELATIVE_TOLERANCE` in `bench/reference.py`, and say which in the history entry.

To see when a result last changed, read `HISTORY.md`, or run `git log -p -- bench/reference/labelled.tsv` for the cells themselves.

## Saved runs

Saved runs in `.benchmarks/` stay local; the tracked record is `bench/history.tsv` (below). `.benchmarks/` is gitignored because timings from different machines are not comparable, and a fresh baseline costs 90 s, so there is nothing worth sharing. Save a baseline before you start, compare against it while you work, and delete the directory whenever you like.

To see every saved run on this machine as a table, or as plots:

```bash
uv run pytest-benchmark compare                       # every saved run, one table per stage
uv run pytest-benchmark compare --histogram=.benchmarks/plots/history
```

Compare only runs with the same workload. Each benchmark id carries the workload
(default or full, seed, sample count, scan interval), and `plot_next` rows carry
the compound name. Each JSON also records the hostname and CPU.

The plot stages drive the real `MainWindow` on Qt's offscreen platform, so no window appears.

## Quality scorecard

`scripts/quality_eval.py` measures what the timings alone do not show. It runs one job
at a time and writes one JSON file. It refuses to run without the Rust fitter.

```bash
uv run python scripts/quality_eval.py --out .benchmarks/quality-new.json
uv run python scripts/quality_eval.py --only M9 --out .benchmarks/quality-new.json   # one measure
```

| Measure | What it covers | Target |
| --- | --- | --- |
| M1 | Median time of every bench stage over 3 rounds; `plot_next` is the mean over its compounds | 45% mean gain over a baseline (`--baseline`), no stage more than 10% slower |
| M2 | Slowest `plot_next` compound; longest freeze of the window while browsing | both under 500 ms |
| M3 | Import, first plot and export at 30, 100 and 150 samples | 150 samples within 1.15 times linear from 30 and from 100, peak memory under 2.5 GiB |
| M7 | Random edits: grid, charts, workbook and replayed session agree | 0 faults |
| M8 | Damaged CDF files, lists, sessions and 4.x inputs | 0 faults |
| M9 | Crashes and failed writes during import, review, session and export | 0 faults |
| M10 | Layout problems in the UI tour at three screen sizes, light and dark; controls the keyboard cannot reach | 0 faults |

The checks live in `bench/quality/`. `pytest bench` does not collect them. The scorecard
lists every fault it found under `found`. The generated 100 and 150 sample studies stay in
`testdata/quality/`.

## Performance history

`bench/history.tsv` is the permanent, tracked record: one row per stage per
run, holding the median of that stage's benchmarks in milliseconds. Record a
run from a committed, clean checkout:

```bash
uv run python -m pytest bench --bench-repeat 3 --benchmark-json=RUN.json
uv run python scripts/record_bench.py RUN.json --machine "Apple M1 Pro, 8 cores"
uv run python scripts/record_bench.py                  # print the history as a table
```

Record only from a quiet machine. Use the same machine label every time for the
same machine, and compare only rows with the same label. The hostname is never
written.

A run also depends on the bench itself. `510ce490` and `a48f5ec8` were measured
before the UI redesign with the harness of that time, so their window stages
(`resize`, `session_roundtrip`, `clear_session` and the plot stages) are not
comparable with later runs. When a change to `bench/` alters what a stage does,
say so in the commit message.

Record a run when a pull request that is meant to change speed has merged, and before a
release. Reading the table: a stage moves by a few percent between identical runs, and
the short stages (`resize`, `detailed_plot`, `deconvolve_hard_windows`) by more, so treat
a change under 10% as noise until a second run repeats it.

## What is measured

| Test | Stage | Default work | Assertion |
| --- | --- | --- | --- |
| `import` | Compound CSV plus CDF import into a fresh database | 30 files | row count |
| `deconvolve_hard_windows[*-4]` | Deconvolution plus integration at the shipped default (level 4, balanced gate) | 12 hard windows | one finite area per channel |
| `deconvolve_hard_windows[*-7]` | Same at level 7 with the noise gate off | `--bench-full` only, 60 windows | as above |
| `plot_first` | First plot after opening: a fresh window, cold caches, full tile grid | 30 tiles | grid and sidebar populated |
| `plot_next` | Next-compound navigation; one identified benchmark per target | 9 targets spread over the list | grid populated after each move |
| `export` | Full Excel export, non-legacy integration | 30 samples | expected sheets and sample rows |
| `startup` | Cold start in a new interpreter until the main window is shown (subprocess) | one window | window shown in the case's mode |
| `session_roundtrip` | Export the session from one window, import it into a freshly opened one | 30 tiles replotted | export and import both succeed, grid populated |
| `regenerate` | Widen one compound's tR window, then change the mass tolerance for every EIC | 30 samples, then every EIC | every EIC present, grid populated |
| `resize` | Shrink, then enlarge, the window with a full tile grid | 30 tiles | final size, grid populated |
| `select_samples` | Focus a third of the samples, then select all | 10, then 30 tiles | focused tile count, grid populated |
| `detailed_plot` | Open the EIC, TIC, and MS dialog for one tile | one dialog | EIC, TIC, and MS loaded |
| `clear_session` | Clear a loaded session, then start a new one in the same mode | fresh window | new window shown, database empty |

Each test runs once per dataset. Labelled compounds carry M+0..M+n channels and go through correction; unlabelled compounds are single-channel. The two are separate rows in the table.

### The datasets

`scripts/generate_bench_data.py` writes `testdata/bench/labelled` and `testdata/bench/unlabelled` deterministically (seed 1). Each has 30 samples (28 biological, 2 mixed standards) and ~100 compounds. Every sample × compound cell is assigned scenarios that mimic difficult real data: overlapping neighbours, near co-elution, shoulders, broad tailing peaks, noise, drifting baselines, retention time shift, trace-level peaks, saturated detector, heavy labelling, unlabelled controls, low internal standard, missing peaks. `manifest.json` records the scenario and true areas of every cell. The harness validates the parameters, generator fingerprint, manifest checksum, and every artifact hash before reuse, and generation replaces a corpus only after all new artifacts are complete.

Import, export and the tile grid scale linearly with samples, so 30 is enough to measure per-item cost. The deconvolution corpus is drawn from cells the generator planted as hard (`HARD_SCENARIOS` in `bench/conftest.py`), interleaved so any prefix is a mix.

## Options

| Flag | Effect |
| --- | --- |
| `--bench-full` | 60 deconvolution windows at levels 4 and 7, and every compound navigated in separately identified `plot_next` rows. This is a distinct workload and requires a matching full baseline. |
| `--bench-repeat N` | N rounds per stage (default 1). Use 3 when a change looks like it moved something by less than 10 %. |
| `--bench-scan-dt-s 0.1` | Generate and use dense-axis data. The scan interval is part of the workload identity and corpus validation. |
| `-k import` | Only the stages whose test name matches. Names: `import`, `deconvolve`, `plot_first`, `plot_next`, `export`, `startup`, `session_roundtrip`, `regenerate`, `resize`, `select_samples`, `detailed_plot`, `clear_session`, `labelled`, `unlabelled`. |
| `--benchmark-compare=0003` | Compare against a specific saved run by its 4-digit prefix instead of the latest. |
| `--benchmark-autosave` | Save this run as a baseline. Leave it off for candidate runs so repeated compares keep pointing at the same baseline. |
| `--benchmark-histogram=PATH` | Change where the plots are written (default `.benchmarks/plots/run`). |
| `--benchmark-disable` | Run the assertions once with no timing or saving. |

All `--benchmark-*` flags are from [pytest-benchmark](https://pytest-benchmark.readthedocs.io/); `uv run pytest bench --help` lists them.

## Reading the table

`Median` is the number to compare. Each `plot_next` target has its own row and
records the compound name in the saved metadata, so one slow compound cannot be
hidden by the median of the rest. `Rounds` is 1 unless you passed
`--bench-repeat`.

Run-to-run noise on a quiet machine is 1 to 3 % for most stages and up to 7 % for labelled export. Treat anything inside 10 % as noise unless `--bench-repeat 3` agrees.

## Typical loop for an optimisation

```bash
git switch -c faster-import
uv run pytest bench -k import --benchmark-autosave     # note the printed baseline id
# edit src/manic/io/eic_importer.py
uv run pytest bench -k import --benchmark-compare=0003 --benchmark-compare-fail=median:10%
# For a full comparison, save a full baseline before editing and select its id:
uv run pytest bench --bench-full --benchmark-compare=0004
./scripts/tests.sh                                     # correctness
```

The bench asserts only cheap invariants, so a faster deconvolution that lands on different peak areas still passes. When touching the fitter, also diff the answers. `bench/areas.py snapshot` fits every compound × sample cell in both cached datasets at levels 4 and 7 (about 6 minutes) and `diff` reports how many cells moved and by how much:

```bash
uv run python bench/areas.py snapshot .benchmarks/areas-before.npz  # on main
uv run python bench/areas.py snapshot .benchmarks/areas-after.npz   # on the branch
uv run python bench/areas.py diff .benchmarks/areas-before.npz .benchmarks/areas-after.npz
```

A pure overhead change should report every cell identical. A change to the optimiser's path will move a handful of ill-determined cells; the diff scores every channel against its own size (floored at one area unit) so a small isotopologue that moves is not hidden behind M+0, and prints the largest changes so they can be judged against `testdata/bench/*/manifest.json` truths. Snapshots record the manifests they were fitted from and compare only across the same generated data, so a branch that rebuilds the cached database (importer or schema change) still diffs cleanly against `main`. Re-running `snapshot` to the same path replaces the file.

### Numerical stability

Fitted areas are not bit-identical across machines. Different CPUs and BLAS libraries round `exp` and matrix products differently in the last digit, and the fitter makes discrete choices (component count, peak shape) by comparing BIC values, so a cell whose two best candidates are nearly tied can flip. `snapshot --perturb 1e-12` measures this on one machine: it nudges every intensity by a random relative amount of that size, far below any instrument's precision and about the size of a BLAS difference, and the diff against an unperturbed snapshot counts the cells that care.

```bash
uv run python bench/areas.py snapshot .benchmarks/areas.npz
uv run python bench/areas.py snapshot --perturb 1e-12 .benchmarks/areas-perturbed.npz
uv run python bench/areas.py diff .benchmarks/areas.npz .benchmarks/areas-perturbed.npz
```

Measured on the 11,700 cells of both bench datasets (levels 4 and 7 together):

| fitter | cells moved > 0.1 % | > 10 % | at level 4 (the default) > 0.1 % |
| --- | --- | --- | --- |
| finite-difference Jacobian (`main` before the exact Jacobian) | 16 | 8 | 2 |
| exact Jacobian for gaussian and bi-gaussian | 3 | 1 | 0 |
| exact Jacobian for all three shapes | 3 | 2 | 0 |
| Rust TRF backend with exact Jacobian for all three shapes | 4 | 3 | 0 |

Finite differences estimate a derivative by subtracting two nearly equal residuals, which magnifies last-digit noise in the inputs; the exact Jacobian does not subtract, so a 1e-12 nudge stays a 1e-12 nudge. The cells that still move are all at level 7 on planted hard scenarios (near co-elution, noisy traces) where the data genuinely do not determine the split. A change to the fitter should keep level 4 at 0 and not raise these counts (the Rust row's one-cell increase at level 7 is a known exception tracked in #330).

## Maintenance

- Generator, helper, source-XLS, corpus-parameter, or artifact changes trigger
  automatic corpus/database rebuilds.
- Cached databases are keyed on every CDF, the compound list, manifest, schema,
  dependency lock, benchmark import configuration, and all application Python
  sources.

- Dense-axis data (closer to instrument scan rates) is available with
  `uv run pytest bench --bench-scan-dt-s 0.1`; import and export slow roughly
  fivefold.
