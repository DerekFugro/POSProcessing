"""Process every recording under a folder that has not been processed yet.

A recording is a folder made by this app's recorder: <name>_YYYYMMDD_HHMMSS (optionally _2, _3)
holding LV_*.000 files. Results go to <recording>\\PPK\\ with PPK_Report.html; the mark CSVs
listed in the recording's marks.csv are updated as usual. <recording>\\PPK\\ppk_status.json
says what happened:

  done     processed (report written)
  waiting  NOAA has not posted base data for that day yet - tried again next time
  failed   something else went wrong (reason in the file) - not retried automatically

Recordings still being written (newest file changed in the last few minutes) are skipped.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .pipeline import Cancelled, Pipeline

OUT_NAME = "PPK"
STATUS_FILE = "ppk_status.json"
DONE, WAITING, FAILED, SKIPPED = "done", "waiting", "failed", "skipped"
RECORDING_RE = re.compile(r".+_\d{8}_\d{6}(_\d+)?$")
MAX_DEPTH = 3                 # e.g. F:\ -> ExtrinsicAran59_x -> SurveyorPOS_y
STILL_WRITING_S = 300.0       # newest POS file changed this recently: still recording
SKIP_DIRS = {"$recycle.bin", "system volume information", OUT_NAME.lower(), "images", "thumbnails"}
# Pipeline errors that mean "NOAA has not posted this day yet" (try again later)
NOAA_NOT_YET = ("No NOAA CORS station with data", "Could not download any base station data")


@dataclass
class PendingResult:
    folder: Path
    state: str
    message: str = ""
    report: Path | None = None


def pos_files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.glob("LV_*.*") if p.suffix[1:].isdigit() and len(p.suffix) == 4)


def find_recordings(root: Path, max_depth: int = MAX_DEPTH) -> list[Path]:
    """Recording folders under root (root itself counts), oldest name first."""
    root = Path(root)
    found = []
    for here, dirs, _files in os.walk(root):
        depth = len(Path(here).relative_to(root).parts)
        dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS] if depth < max_depth else []
        p = Path(here)
        if RECORDING_RE.match(p.name) and pos_files(p):
            found.append(p)
    return sorted(found, key=lambda p: p.name)


def read_status(folder: Path) -> dict:
    try:
        return json.loads((folder / OUT_NAME / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_status(folder: Path, state: str, message: str, report: Path | None):
    out = folder / OUT_NAME
    out.mkdir(parents=True, exist_ok=True)
    (out / STATUS_FILE).write_text(json.dumps({
        "state": state, "message": message, "report": str(report) if report else "",
        "time": dt.datetime.now().isoformat(timespec="seconds")}, indent=2), encoding="utf-8")


def still_writing(folder: Path, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    files = pos_files(folder)
    return bool(files) and now - max(f.stat().st_mtime for f in files) < STILL_WRITING_S


def process_pending(settings, root: Path, log=print, progress=None, cancelled=lambda: False,
                    run=None) -> list[PendingResult]:
    """Process each recording under root that is new or was waiting for NOAA data."""
    progress = progress or (lambda f, m: None)
    run = run or (lambda files, out: Pipeline(settings, log=log, cancelled=cancelled).run(files, [], out))
    recordings = find_recordings(root)
    log(f"Found {len(recordings)} recording(s) under {root}.")
    results = []
    for k, folder in enumerate(recordings):
        if cancelled():
            raise Cancelled()
        progress(k / max(len(recordings), 1), f"{folder.name}")
        prev = read_status(folder).get("state", "")
        if prev in (DONE, FAILED):
            results.append(PendingResult(folder, SKIPPED, f"already {prev}"))
            continue
        if still_writing(folder):
            results.append(PendingResult(folder, SKIPPED, "still being recorded"))
            continue
        log(f"=== Processing {folder} ===")
        try:
            res = run([str(f) for f in pos_files(folder)], folder / OUT_NAME)
        except Cancelled:
            raise
        except Exception as exc:                        # one bad recording must not stop the rest
            state, msg, report = FAILED, str(exc), None
        else:
            errors = [sr.error for sr in res.sessions if sr.error]
            report = res.report_html
            if errors and all(any(n in e for n in NOAA_NOT_YET) for e in errors):
                state, msg = WAITING, "NOAA base data not posted yet: " + errors[0]
            elif errors:
                state, msg = FAILED, "; ".join(errors)
            else:
                marks = len(getattr(res, "marks", []))
                state, msg = DONE, f"{len(res.sessions)} session(s), {marks} image CSV(s) updated"
        _write_status(folder, state, msg, report)
        log(f"{folder.name}: {state} - {msg}")
        results.append(PendingResult(folder, state, msg, report))
    progress(1.0, "Done")
    return results


def summary(results: list[PendingResult]) -> str:
    counts = {s: sum(r.state == s for r in results) for s in (DONE, WAITING, FAILED, SKIPPED)}
    return (f"{counts[DONE]} processed, {counts[WAITING]} waiting for NOAA data, {counts[FAILED]} failed, "
            f"{counts[SKIPPED]} skipped (already done or still recording).")
