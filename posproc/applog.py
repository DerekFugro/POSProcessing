"""App log on disk: everything the window's log panels show, with date, time and source.

- One file per day: <DATA_DIR>\\logs\\POSProcessing_YYYYMMDD.log, kept KEEP_DAYS days.
- While recording, the same lines also go to <session folder>\\app_log.txt, so the record of
  what happened (lever-arm checks, Navigate commands, errors) travels with the data.

Thread-safe; writing never raises (a full or missing drive must not stop recording).
"""
from __future__ import annotations

import datetime as dt
import threading
from pathlib import Path

KEEP_DAYS = 90
FILE_PREFIX = "POSProcessing_"
FILE_SUFFIX = ".log"
SESSION_LOG_NAME = "app_log.txt"


class AppLog:
    def __init__(self, folder: Path, keep_days: int = KEEP_DAYS, clock=dt.datetime.now):
        self.folder, self.keep_days, self.clock = Path(folder), keep_days, clock
        self.session_log: Path | None = None
        self._lock = threading.Lock()
        self.error = ""               # last write problem, for the Diagnostics tab
        self.prune()

    def path_for(self, day: dt.date) -> Path:
        return self.folder / f"{FILE_PREFIX}{day:%Y%m%d}{FILE_SUFFIX}"

    def write(self, source: str, text: str) -> None:
        now = self.clock()
        lines = [f"{now:%Y-%m-%d %H:%M:%S} [{source}] {line}" for line in str(text).splitlines() or [""]]
        block = "\n".join(lines) + "\n"
        with self._lock:
            for path in (self.path_for(now.date()), self.session_log):
                if path is None:
                    continue
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with open(path, "a", encoding="utf-8") as fh:
                        fh.write(block)
                except OSError as exc:
                    self.error = f"Cannot write the log {path}: {exc}"

    def start_session(self, folder: str | Path) -> None:
        """Also write into <folder>\\app_log.txt until end_session()."""
        with self._lock:
            self.session_log = Path(folder) / SESSION_LOG_NAME if folder else None

    def end_session(self) -> None:
        with self._lock:
            self.session_log = None

    def prune(self) -> None:
        """Delete daily logs older than keep_days (by the date in the name)."""
        cutoff = self.clock().date() - dt.timedelta(days=self.keep_days)
        for p in self.folder.glob(f"{FILE_PREFIX}*{FILE_SUFFIX}"):
            try:
                day = dt.datetime.strptime(p.stem[len(FILE_PREFIX):], "%Y%m%d").date()
            except ValueError:
                continue
            if day < cutoff:
                try:
                    p.unlink()
                except OSError:
                    pass


_LOG: AppLog | None = None


def get() -> AppLog | None:
    return _LOG


def init(folder: Path) -> AppLog:
    global _LOG
    _LOG = AppLog(folder)
    return _LOG


def write(source: str, text: str) -> None:
    """Write to the app log if init() was called (GUI); no-op otherwise (tests, CLI)."""
    if _LOG is not None:
        _LOG.write(source, text)
