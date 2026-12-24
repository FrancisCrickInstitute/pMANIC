"""M10: run the UI tour and look for layout problems on every screen it captures.

    layout.py OUT_DIR WIDTHxHEIGHT light|dark

Prints one JSON line with the distinct problems. The offscreen screen is as large
as the window, so a window that outgrows it is a problem too.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

out, size, scheme = sys.argv[1:4]
width, height = map(int, size.split("x"))
with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
    json.dump(
        {"screens": [{"name": "screen", "x": 0, "y": 0, "width": width, "height": height,
                      "logicalDpi": 72, "dpr": 1}]},
        handle,
    )
os.environ["QT_QPA_PLATFORM"] = f"offscreen:configfile={handle.name}"

import ui_tour  # noqa: E402

problems: dict[str, str] = {}
capture = ui_tour.Tour.save
finish = ui_tour.tour_steps


def save(tour, widget, suffix=""):
    capture(tour, widget, suffix)
    for problem in ui_tour.layout_problems(widget):
        # This tour step sets a window height of its own, which the smallest screen cannot hold.
        if "does not fit" in problem and tour.step == "window_1280x800" and height < 800:
            continue
        problems.setdefault(f"{type(widget).__name__}: {problem}", tour.saved[-1])


def steps(tour):
    finish(tour)
    for note in tour.errors:
        problems.setdefault(f"tour step failed: {note.splitlines()[0]} {note.splitlines()[-1]}", "")
    for note in tour.skipped:
        problems.setdefault(f"tour step skipped: {note}", "")


ui_tour.Tour.save = save
ui_tour.tour_steps = steps
sys.argv = ["ui_tour.py", out, "--size", size, "--scheme", scheme]
try:
    ui_tour.main()
finally:
    os.unlink(handle.name)
print("RESULT " + json.dumps([f"{size} {scheme} {text}" + (f" [{shot}]" if shot else "") for text, shot in problems.items()]))
