"""Log POS LV data from the PCS Ethernet Logging Data Port (TCP 5603) to .000/.001 files.

The PCS sends the same byte stream it writes to its own USB logging, so the files
this writes are read by the processing side unchanged. The logger only listens:
it never sends anything to the PCS, so it cannot change POS settings.

Command line:
  python -m posproc.logger --host 192.168.0.40 --out D:\\POSLogs
"""
from __future__ import annotations

import argparse
import datetime as dt
import socket
import struct
import sys
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path

from .marks import TIME_TYPES, MarkRecorder
from .pcs import ZERO_LEVER_WARNING, lever_arms_from_msg20

DEFAULT_HOST = "192.168.0.40"        # your trucks' PCS (Applanix factory default is 192.168.53.100)
DEFAULT_PORT = 5603                  # Ethernet Logging Data Port (POS ICD)
DEFAULT_SESSION_NAME = "SurveyorPOS"  # each Start makes <out>\<name>_YYYYMMDD_HHMMSS
FILE_SIZE = 8 * 1024 * 1024          # same ~8 MB split as PCS USB logging (only between records)
WAIT_RECORD_MAX = 1024 * 1024        # no POS record start in this much data: write it as received
RECV_SIZE = 65536
CONNECT_TIMEOUT_S = 5.0
RECV_TIMEOUT_S = 2.0
NO_DATA_WARN_S = 5.0
RECONNECT_WAIT_S = 3.0
REQUIRED_GROUPS = {1: "navigation", 2: "RMS", 3: "GNSS status", 10001: "raw GNSS"}
ALIGN_STATUS = {0: "Full navigation", 1: "Fine alignment", 2: "GC CHI 2 (aligning with GNSS)",
                3: "PC CHI 2 (aligning, no GNSS)", 4: "GC CHI 1 (aligning with GNSS)",
                5: "PC CHI 1 (aligning, no GNSS)", 6: "Coarse levelling", 7: "Initial solution", 8: "No solution"}
GNSS_STATUS = {-1: "unknown", 0: "no data", 1: "C/A 2D", 2: "C/A 3D", 3: "DGPS 2D", 4: "DGPS 3D",
               5: "RTK float", 6: "RTK wide-lane", 7: "RTK fixed", 8: "P-code", 9: "OmniSTAR HP",
               10: "OmniSTAR XP", 11: "OmniSTAR VBS", 13: "OmniSTAR G2", 14: "Trimble RTX"}


NAV_MODE_MSG = 50            # Message 50 echo: navigation mode byte at record offset 10
NAV_MODE_MSG_MIN_BC = 8
NAV_MODE_OFFSET = 10


@dataclass
class LiveStatus:
    connected: bool = False
    state: str = "Stopped"
    bytes_total: int = 0
    rate_kbps: float = 0.0
    files: list[str] = field(default_factory=list)
    current_file: str = ""
    session_folder: str = ""
    lever_gnss: tuple[float, float, float] | None = None   # ref->GNSS from Message 20, once seen
    nav_time: float = 0.0         # time.time() when Group 1 (navigation) last arrived; 0 = never
    time1: float = float("nan")   # Group 1 Time 1, seconds of week
    time_type: int = -1           # 0 POS, 1 GPS, 2 UTC (low nibble of the time-types byte)
    roll: float = float("nan")
    pitch: float = float("nan")
    group_rates: dict[int, float] = field(default_factory=dict)
    lat: float = float("nan")
    lon: float = float("nan")
    h: float = float("nan")
    speed: float = float("nan")
    heading: float = float("nan")
    rms_neu: tuple[float, float, float] = (float("nan"),) * 3
    rms_rph: tuple[float, float, float] = (float("nan"),) * 3     # roll, pitch, heading deg
    align: int = -1
    nav_mode: int = -1            # POS navigation mode from its Message 50 echo: 1 Standby, 2 Navigate
    nav_mode_time: float = 0.0    # time.time() of the last Message 50 echo; 0 = never
    nav_switch: str = ""          # what the app is doing about Standby (posproc.poscontrol states)
    msg20: bytes = b""            # latest raw Message 20 / 22 from the POS (lever arms) and when
    msg20_time: float = 0.0
    msg22: bytes = b""
    msg22_time: float = 0.0
    write_error: str = ""         # recording: cannot write to the drive (unplugged / full); '' = writing
    lost_bytes: int = 0           # POS data that could not be written while write_error was set
    lever_check: str = ""         # posproc.leverarms states: ok, mismatch, no_database, waiting, off
    lever_detail: str = ""        # plain-language reason / differences
    lever_diffs: list = field(default_factory=list)
    source_ip: str = ""           # address the data came from (found automatically)
    gnss_status: str = ""
    nsv: int = 0
    since_data_s: float = 0.0
    warnings: list[str] = field(default_factory=list)
    error: str = ""


def session_folder(out_root: Path, name: str, when: dt.datetime) -> Path:
    """out_root / <name>_YYYYMMDD_HHMMSS, with _2, _3 ... added if that folder already exists."""
    base = Path(out_root) / f"{name}_{when:%Y%m%d_%H%M%S}"
    folder, n = base, 2
    while folder.exists():
        folder, n = base.with_name(f"{base.name}_{n}"), n + 1
    return folder


def nav_row(s: LiveStatus) -> dict:
    """The latest navigation values as a flat dict (mark CSV row / status reply)."""
    n, e, d = s.rms_neu
    return {"time1_s": s.time1, "time_type": TIME_TYPES.get(s.time_type, ""), "lat_deg": s.lat, "lon_deg": s.lon,
            "height_m": s.h, "roll_deg": s.roll, "pitch_deg": s.pitch, "heading_deg": s.heading,
            "speed_mps": s.speed, "align_status": s.align, "rms_n_m": n, "rms_e_m": e, "rms_d_m": d}


RECORD_TAGS = (b"$GRP", b"$MSG")
RECORD_HEAD = 8                      # tag + ushort id + ushort byte count (record length - 8)


class _RecordStarts:
    """Follows the POS records through the byte stream (by their byte counts) and says where
    each new record starts in a chunk, so a file is only ever split between records - like the
    POS's own USB logging. If the stream is out of step (a record not ending in "$#"), it slides
    forward a byte at a time until it finds a record start again."""

    def __init__(self):
        self.reset()

    def reset(self):
        self._head = b""             # start of a record header not complete yet
        self._left = 0               # bytes of the current record still to come
        self._end = b""              # last bytes of the current record (should be "$#")

    def starts(self, data: bytes) -> list[int]:
        """Positions in data where a complete-header record starts."""
        out, pos, n = [], 0, len(data)
        while pos < n:
            if self._left:
                take = min(self._left, n - pos)
                self._end = (self._end + data[pos + take - 2:pos + take] if take >= 2
                             else self._end + data[pos:pos + take])[-2:]
                pos += take
                self._left -= take
                if not self._left and self._end != b"$#":
                    self._head = b""                     # out of step: look for the next record
                continue
            take = min(RECORD_HEAD - len(self._head), n - pos)
            self._head += data[pos:pos + take]
            pos += take
            if len(self._head) < RECORD_HEAD:
                break
            if self._head[:4] in RECORD_TAGS:
                if pos - RECORD_HEAD >= 0:
                    out.append(pos - RECORD_HEAD)
                self._left = struct.unpack_from("<H", self._head, 6)[0]
                self._head, self._end = b"", b""
            else:
                self._head = self._head[1:]              # out of step: slide one byte
        return out


class _StreamWatcher:
    """Parses complete records from the live stream for the status display only."""

    def __init__(self):
        self.buf = b""
        self.counts: Counter = Counter()
        self.history: deque = deque()          # (time, Counter snapshot)
        self.status = LiveStatus()
        self.on_nav = None                     # called with a dict per Group 1 epoch (marks)

    def feed(self, data: bytes):
        self.buf += data
        b, i, n = self.buf, 0, len(self.buf)
        while True:
            j = b.find(b"$", i)
            if j < 0:
                self.buf = b""
                return
            if j + 8 > n:
                self.buf = b[j:]
                return
            tag = b[j:j + 4]
            if tag not in (b"$GRP", b"$MSG"):
                i = j + 1
                continue
            rid, bc = struct.unpack_from("<HH", b, j + 4)
            end = j + 8 + bc
            if end > n:
                self.buf = b[j:]
                return
            if b[end - 2:end] != b"$#":
                i = j + 1
                continue
            if tag == b"$GRP":
                self.counts[rid] += 1
                self._group(rid, b, j, bc)
            elif rid == 20:
                self.status.lever_gnss = lever_arms_from_msg20(b, j).ref_to_gnss1
                self.status.msg20, self.status.msg20_time = bytes(b[j:end]), time.time()
            elif rid == 22:
                self.status.msg22, self.status.msg22_time = bytes(b[j:end]), time.time()
            elif rid == NAV_MODE_MSG and bc >= NAV_MODE_MSG_MIN_BC:
                self.status.nav_mode, self.status.nav_mode_time = b[j + NAV_MODE_OFFSET], time.time()
            i = end

    def _group(self, gid, b, j, bc):
        s = self.status
        if gid == 1:
            s.nav_time = time.time()
        if gid == 1 and bc == 132:
            s.time1 = struct.unpack_from("<d", b, j + 8)[0]
            s.time_type = b[j + 32] & 0x0F
            s.lat, s.lon, s.h = struct.unpack_from("<ddd", b, j + 34)
            s.roll, s.pitch, s.heading = struct.unpack_from("<ddd", b, j + 34 + 24 + 12)
            s.speed = struct.unpack_from("<f", b, j + 34 + 24 + 12 + 32 + 4)[0]
            s.align = b[j + 134]
            if self.on_nav:
                self.on_nav(nav_row(s))
        elif gid == 2 and bc == 80:
            n, e, d = struct.unpack_from("<fff", b, j + 34)
            s.rms_neu = (n, e, d)
            s.rms_rph = struct.unpack_from("<fff", b, j + 58)
        elif gid == 3:
            st, nsv = struct.unpack_from("<bB", b, j + 34)
            s.gnss_status, s.nsv = GNSS_STATUS.get(st, f"mode {st}"), nsv

    def rates(self, now: float) -> dict[int, float]:
        self.history.append((now, Counter(self.counts)))
        while self.history and now - self.history[0][0] > 5:
            self.history.popleft()
        t0, c0 = self.history[0]
        span = now - t0
        if span < 0.5:
            return {}
        return {g: (self.counts[g] - c0.get(g, 0)) / span for g in sorted(self.counts)}


class PcsLogger:
    """Connects to the PCS logging port and writes LV_1_YYYYMMDDHHMM.nnn files into a new
    <session_name>_YYYYMMDD_HHMMSS folder under out_root (one folder per logger run)."""

    def __init__(self, host: str, out_root: Path, port: int = DEFAULT_PORT, prefix: str = "LV_1",
                 file_size: int = FILE_SIZE, on_status=None, log=print,
                 session_name: str = DEFAULT_SESSION_NAME):
        self.host, self.port, self.prefix, self.file_size = host, port, prefix, file_size
        self.out_root = Path(out_root)
        self.session_name = session_name.strip() or DEFAULT_SESSION_NAME
        self.on_status, self.log = on_status or (lambda s: None), log
        self._stop = threading.Event()
        self._fh = None
        self._seq = 0
        self._base = ""
        self._folder: Path | None = None
        self._lost_since = 0.0
        self._records = _RecordStarts()
        self._wait_record = True                 # each connection's data starts a file at a record
        self._skipped = bytearray()              # data held while waiting for the first record start
        self.watch = _StreamWatcher()
        self.marks = MarkRecorder()
        self.closed_marks: list[dict] = []
        self.watch.on_nav = self.marks.add_nav

    # ---------- control ----------
    def stop(self):
        self._stop.set()

    def run(self) -> LiveStatus:
        """Blocking loop: connect, log, reconnect on drops, until stop() is called."""
        s = self.watch.status
        start_wall = time.time()
        last_data, last_tick, bytes_at_tick = time.time(), time.time(), 0
        try:
            while not self._stop.is_set():
                s.state = f"Connecting to {self.host}:{self.port}..."
                self._emit()
                try:
                    sock = socket.create_connection((self.host, self.port), timeout=CONNECT_TIMEOUT_S)
                except OSError as exc:
                    s.connected, s.error = False, f"Cannot connect to {self.host}:{self.port} ({exc})"
                    self.log(s.error)
                    self._emit()
                    self._stop.wait(RECONNECT_WAIT_S)
                    continue
                sock.settimeout(RECV_TIMEOUT_S)
                self._flush_skipped()
                self._records.reset()                   # new stream: a new file from its first record
                self._wait_record = True
                s.connected, s.error, s.state = True, "", "Logging"
                self.log(f"Connected to {self.host}:{self.port}")
                last_data = time.time()
                try:
                    while not self._stop.is_set():
                        try:
                            data = sock.recv(RECV_SIZE)
                        except socket.timeout:
                            data = None
                        now = time.time()
                        if data == b"":
                            raise ConnectionError("PCS closed the connection")
                        if data:
                            self._write(data)               # never raises: a drive problem must not
                            self.watch.feed(data)           # drop the POS connection
                            s.bytes_total += len(data)
                            last_data = now
                        s.since_data_s = now - last_data
                        if now - last_tick >= 1.0:
                            s.rate_kbps = (s.bytes_total - bytes_at_tick) / (now - last_tick) / 1024
                            bytes_at_tick, last_tick = s.bytes_total, now
                            s.group_rates = self.watch.rates(now)
                            s.warnings = self._warnings(now - start_wall, s)
                            if s.write_error:
                                self._try_resume()
                            self.marks.tick()
                            self._emit()
                except (OSError, ConnectionError) as exc:
                    s.connected, s.error = False, f"Connection lost: {exc}. Reconnecting..."
                    self.log(s.error)
                    self._emit()
                    self._stop.wait(RECONNECT_WAIT_S)
                finally:
                    sock.close()
        finally:
            self._flush_skipped()
            self._close_file()
            self.closed_marks = self.marks.close_all()
            s.connected, s.state = False, "Stopped"
            self._emit()
        return s

    # ---------- files ----------
    def _new_session(self):
        now = dt.datetime.now()
        self._folder = session_folder(self.out_root, self.session_name, now)
        self._folder.mkdir(parents=True, exist_ok=True)
        self.watch.status.session_folder = str(self._folder)
        self.log(f"Session folder {self._folder}")
        base = f"{self.prefix}_{now:%Y%m%d%H%M}"
        while any(self._folder.glob(base + ".*")):          # never overwrite an earlier log
            now += dt.timedelta(minutes=1)
            base = f"{self.prefix}_{now:%Y%m%d%H%M}"
        self._base, self._seq = base, 0

    def _open_next(self):
        self._close_file()
        if not self._base:
            self._new_session()
        path = self._folder / f"{self._base}.{self._seq:03d}"
        self._seq += 1
        self._fh = open(path, "wb")
        self.watch.status.files.append(str(path))
        self.watch.status.current_file = str(path)
        self.log(f"Writing {path}")

    def _write(self, data: bytes):
        """Write to the current file. A new file is only started where a POS record starts (the
        first record start after the size limit), so every file is whole records like the POS's
        USB files. If the drive is unplugged or full, keep the POS connection, count the lost data
        and try again every second (_try_resume)."""
        s = self.watch.status
        starts = self._records.starts(data)
        if s.write_error:
            s.lost_bytes += len(data)
            return
        try:
            if self._wait_record:                        # (re)connected or drive back: the new
                if starts:                               # file begins at a record start; the
                    skipped = len(self._skipped) + starts[0]  # piece of record before it is dropped
                    if skipped:
                        self.log(f"Skipped {skipped} bytes (part of a POS record) to start the file on a record.")
                    data, starts = data[starts[0]:], [p - starts[0] for p in starts]
                elif len(self._skipped) + len(data) <= WAIT_RECORD_MAX:
                    self._skipped += data
                    return
                else:                                    # no POS records seen: keep it all as sent
                    self.log("No POS records found in the data - writing it as received.")
                    data, starts = bytes(self._skipped) + data, []
                self._skipped = bytearray()
                self._wait_record = False
                if self._fh is None or self._fh.tell():
                    self._open_next()
            if self._fh is None:
                self._open_next()
            size = self._fh.tell()
            cut = next((p for p in starts if size + p >= self.file_size), None)
            if cut is None and size >= self.file_size + WAIT_RECORD_MAX:
                cut = 0                                  # no record starts at all: split anyway
            if cut is not None:
                self._fh.write(data[:cut])
                self._open_next()
                data = data[cut:]
            self._fh.write(data)
        except OSError as exc:
            s.write_error = f"Cannot write to {self._folder or self.out_root}: {exc}"
            s.lost_bytes += len(data)
            self._lost_since = time.time()
            self._drop_file()
            self.log(f"ERROR: {s.write_error}. Still connected to the POS; trying again every second.")

    def _flush_skipped(self):
        """Data held while waiting for a record start that never came (not POS records, or the
        connection ended): keep it rather than lose it."""
        if not self._skipped:
            return
        data, self._skipped = bytes(self._skipped), bytearray()
        self._wait_record = False
        self._write(data)
        self._wait_record = True

    def _try_resume(self):
        """Drive back (or space freed): carry on in the next file of the same recording."""
        s = self.watch.status
        try:
            if self._folder is not None:
                self._folder.mkdir(parents=True, exist_ok=True)
            self._open_next()
        except OSError:
            self._drop_file()
            return
        self._wait_record = True
        gap = time.time() - self._lost_since
        self.log(f"Writing again after {gap:.0f} s: {s.lost_bytes / 1e6:.1f} MB of POS data could not be "
                 f"written (a gap in the recording).")
        s.write_error = ""

    def _drop_file(self):
        """Forget a file handle on a drive that has gone (closing it may fail too)."""
        if self._fh:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def _close_file(self):
        if self._fh:
            try:
                self._fh.flush()
                self._fh.close()
            except OSError as exc:
                self.log(f"ERROR closing {self.watch.status.current_file}: {exc}")
            self._fh = None

    # ---------- status ----------
    def _warnings(self, elapsed: float, s: LiveStatus) -> list[str]:
        w = [s.write_error] if s.write_error else []      # first: nothing is being saved
        if s.since_data_s > NO_DATA_WARN_S:
            w.append(f"No data for {s.since_data_s:.0f} s - is the PCS navigating and logging port groups set?")
        if s.lever_gnss is not None and all(v == 0.0 for v in s.lever_gnss):
            w.append(ZERO_LEVER_WARNING)
        if elapsed > 10:
            # never seen, or stopped arriving (no records in the last few seconds)
            missing = [f"{g} ({name})" for g, name in REQUIRED_GROUPS.items()
                       if self.watch.counts[g] == 0 or s.group_rates.get(g, 0) == 0]
            if missing:
                w.append("Not receiving group " + ", ".join(missing) +
                         " - add it in POSView: Logging > Ethernet Logging group select.")
        return w

    def _emit(self):
        self.on_status(self.watch.status)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Log POS LV Ethernet logging port to .000 files")
    ap.add_argument("--host", default=DEFAULT_HOST, help=f"PCS IP address (default {DEFAULT_HOST})")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--out", required=True, help="Folder for logs (a <name>_YYYYMMDD_HHMMSS subfolder is made)")
    ap.add_argument("--name", default=DEFAULT_SESSION_NAME, help=f"Session folder name (default {DEFAULT_SESSION_NAME})")
    a = ap.parse_args(argv)
    lg = PcsLogger(a.host, Path(a.out), a.port, session_name=a.name)
    last = [0.0]

    def show(s: LiveStatus):
        if time.time() - last[0] < 5:
            return
        last[0] = time.time()
        g = ", ".join(f"G{k}:{v:.0f}Hz" for k, v in s.group_rates.items() if k in REQUIRED_GROUPS)
        print(f"{s.state} | {s.bytes_total / 1e6:.1f} MB {s.rate_kbps:.0f} kB/s | {g} | "
              f"GNSS {s.gnss_status} {s.nsv} sv | " + " | ".join(s.warnings), flush=True)

    lg.on_status = show
    print("Press Ctrl+C to stop.")
    t = threading.Thread(target=lg.run, daemon=True)
    t.start()
    try:
        while t.is_alive():
            t.join(0.5)
    except KeyboardInterrupt:
        lg.stop()
        t.join(10)
    print("Files:\n  " + "\n  ".join(lg.watch.status.files))
    return 0


if __name__ == "__main__":
    sys.exit(main())
