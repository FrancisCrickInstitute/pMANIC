#!/usr/bin/env python3
"""Run MANIC's engineering quality measures and write one JSON scorecard.

    uv run python scripts/quality_eval.py --out .benchmarks/quality-new.json
    uv run python scripts/quality_eval.py --only M7 M9 --out .benchmarks/quality-new.json
    uv run python scripts/quality_eval.py --baseline .benchmarks/quality-base.json --out ...

Everything runs one job after another. On a shared machine wrap the whole command
in a CPU and memory limit. With --only, the other measures already in OUT are kept.
What each measure covers, and its target, is in bench/README.md.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import statistics
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUALITY = ROOT / "bench" / "quality"
DATASETS = ("labelled", "unlabelled")
SIZES = (30, 100, 150)
# The three-round bench is the longest child, at about 20 minutes.
TIMEOUT_S = 3600
SCREENS = ("1366x768", "1440x900", "2560x1410")


def _env() -> dict[str, str]:
    paths = os.pathsep.join(map(str, (ROOT / "src", ROOT / "bench")))
    return {**os.environ, "QT_LOGGING_RULES": "qt.qpa.*=false", "PYTHONPATH": paths}


def _run(*command) -> subprocess.CompletedProcess:
    """One child at a time, in its own session so a hang takes its workers down with it."""
    child = subprocess.Popen(
        [sys.executable, *map(str, command)], cwd=ROOT, env=_env(), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    )
    try:
        out, err = child.communicate(timeout=TIMEOUT_S)
    except BaseException as exc:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()
        if isinstance(exc, subprocess.TimeoutExpired):
            raise SystemExit(f"{command} hung for {TIMEOUT_S} s") from None
        raise
    return subprocess.CompletedProcess(command, child.returncode, out, err)


def _script(name: str, *args) -> object:
    """The JSON a script prints after RESULT; a crash of the script ends the run."""
    done = _run(QUALITY / name, *args)
    lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT ")]
    if done.returncode or not lines:
        raise SystemExit(f"{name} {args} failed ({done.returncode}):\n{done.stdout[-2000:]}\n{done.stderr[-4000:]}")
    return json.loads(lines[-1].removeprefix("RESULT "))


def _checks(module: str) -> dict:
    """Run one module of checks; every fault it reports, or a crash, is one fault."""
    with tempfile.TemporaryDirectory() as scratch:
        report = Path(scratch) / "report.xml"
        done = _run("-m", "pytest", "-q", QUALITY / module, f"--junitxml={report}")
        if done.returncode not in (0, 1) or not report.exists():
            raise SystemExit(f"{module} did not run:\n{done.stdout[-4000:]}\n{done.stderr[-2000:]}")
        cases = list(ET.parse(report).getroot().iter("testcase"))
    faults, failed = [], set()
    for case in cases:
        name = case.get("name")
        found = [p.get("value") for p in case.iter("property") if p.get("name") == "fault"]
        broken = [e.get("message", "") for e in (*case.iter("failure"), *case.iter("error"))]
        assert not list(case.iter("skipped")), f"{name} was skipped"
        if found or broken:
            failed.add(name)
        faults += [f"{name}: {text}" for text in found]
        faults += [f"{name}: {(text or 'failed').splitlines()[0][:300]}" for text in broken if "fault(s):" not in text]
    return {"checks": len({c.get("name") for c in cases}), "failed_checks": len(failed), "faults": len(faults), "found": faults}


def _bench(repeat: int) -> dict[str, dict]:
    with tempfile.TemporaryDirectory() as scratch:
        out = Path(scratch) / "bench.json"
        done = _run("-m", "pytest", "bench", "-q", "--bench-repeat", repeat, f"--benchmark-json={out}")
        if done.returncode:
            raise SystemExit(f"the bench failed:\n{done.stdout[-4000:]}\n{done.stderr[-2000:]}")
        return json.loads(out.read_text())


def stage_medians(bench: dict) -> dict[str, float]:
    """Median ms per stage and dataset; plot_next is the mean over its compounds."""
    rows: dict[str, list[float]] = {}
    for row in bench["benchmarks"]:
        dataset = next(d for d in reversed(DATASETS) if d in row["fullname"].replace("-", " ").replace("[", " ").split())
        stage = row["fullname"].split("::")[1].split("[")[0].removeprefix("test_")
        rows.setdefault(f"{stage}/{dataset}", []).append(row["stats"]["median"] * 1000)
    return {stage: round(statistics.fmean(values), 2) for stage, values in sorted(rows.items())}


def m1(state) -> dict:
    return {"stages_ms": stage_medians(state["bench"]())}


def m2(state) -> dict:
    slowest = max(
        (row["stats"]["median"] * 1000, row["name"])
        for row in state["bench"]()["benchmarks"] if "plot_next" in row["fullname"]
    )
    stalls = {dataset: _script("stall.py", dataset) for dataset in DATASETS}
    return {
        "slowest_plot_next_ms": round(slowest[0], 1), "slowest_plot_next": slowest[1],
        "longest_stall_ms": max(s["longest_ms"] for s in stalls.values()), "stalls": stalls,
    }


def _study(dataset: str, size: int) -> Path:
    """A generated study; the 30-sample one is the bench's own."""
    data = ROOT / "testdata" / ("bench" if size == SIZES[0] else f"quality/{size}")
    if not (data / dataset / "manifest.json").exists():
        done = _run("scripts/generate_bench_data.py", "--mode", dataset, "--n-samples", size, "--out", data)
        if done.returncode:
            raise SystemExit(f"could not generate {data}:\n{done.stderr[-4000:]}")
    return data / dataset


def m3(_state) -> dict:
    runs = {}
    for dataset in DATASETS:
        for size in SIZES:
            runs[f"{dataset}/{size}"] = _script("scaling.py", dataset, _study(dataset, size))
    # A fixed cost can hide growth from 30 samples, so the largest two are compared as well.
    growth = {
        f"{dataset}/{stage} {small}-{large}": round(
            runs[f"{dataset}/{large}"]["seconds"][stage]
            / (runs[f"{dataset}/{small}"]["seconds"][stage] * large / small), 3)
        for dataset in DATASETS
        for stage in ("import", "first_plot", "export")
        for small, large in ((SIZES[0], SIZES[-1]), (SIZES[1], SIZES[-1]))
    }
    return {
        "worst_growth": max(growth.values()), "growth_vs_linear": growth,
        "peak_rss_mb": max(r["peak_rss_mb"] for r in runs.values()), "runs": runs,
    }


def m10(_state) -> dict:
    _study("labelled", SIZES[0])  # the tour's data
    keyboard = _checks("test_keyboard.py")
    layout = []
    for size in SCREENS:
        for scheme in ("light", "dark"):
            out = ROOT / ".benchmarks" / "tour" / f"{size}-{scheme}"
            layout += _script("layout.py", out, size, scheme)
    return {
        "faults": keyboard["faults"] + len(layout),
        "layout_problems": len(layout), "unreachable_controls": keyboard["faults"],
        "found": keyboard["found"] + layout,
    }


MEASURES = {
    "M1": m1, "M2": m2, "M3": m3,
    "M7": lambda _state: _checks("test_consistency.py"),
    "M8": lambda _state: _checks("test_inputs.py"),
    "M9": lambda _state: _checks("test_durability.py"),
    "M10": m10,
}


def compare(card: dict, base: dict) -> dict:
    """M1 against a baseline scorecard: improvement in per cent of the time per stage."""
    new, old = card["M1"]["stages_ms"], base["M1"]["stages_ms"]
    gains = {stage: round(100 * (1 - new[stage] / ms), 1) for stage, ms in old.items()}
    return {"mean_gain_pct": round(statistics.fmean(gains.values()), 1), "worst_gain_pct": min(gains.values()), "gain_pct": gains}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", nargs="+", choices=MEASURES, default=list(MEASURES))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, help="scorecard to compare M1 with")
    parser.add_argument("--repeat", type=int, default=3, help="bench rounds (default 3)")
    args = parser.parse_args()

    sys.path.insert(0, str(ROOT / "src"))
    from manic.processors import rust_fitter

    if not rust_fitter.is_available():
        raise SystemExit("The Rust peak fitter is not built. Run: bash scripts/build_rust_fitter.sh")

    cached: list[dict] = []

    def bench() -> dict:
        if not cached:
            cached.append(_bench(args.repeat))
        return cached[0]

    card = json.loads(args.out.read_text()) if args.out.exists() else {}
    for name in args.only:
        print(f"{name} ...", flush=True)
        card[name] = MEASURES[name]({"bench": bench})
        if name == "M1" and args.baseline:
            card[name] |= compare(card, json.loads(args.baseline.read_text()))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(card, indent=2, ensure_ascii=False) + "\n")
        summary = {k: v for k, v in card[name].items() if isinstance(v, (int, float))}
        print(f"{name} {summary}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
