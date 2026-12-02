"""Check the POS lever arms against the ARAN database, and copy them database -> POS on request.

The ARAN database (local SQL Server, table dbo.PoslvConfiguration) is the truck's record of its
measured lever arms. The POS reports its own in Message 20 (IMU, primary GNSS, IMU mounting
angles) and Message 22 (DMI) about once a second. A difference of 1 cm / 0.05 deg or more is a
warning only (Derek, 2026-12-02): it never stops recording or the switch to Navigate.

Byte positions (record starts at '$MSG'), checked 2026-11-29 on ARAN59 (LV-220 S/N 10481) against
the database values: Message 20 ref->IMU at 13, ref->primary GNSS at 25, IMU mounting angles
(degrees) at 61; Message 22 ref->DMI at 14. All 3 x float32, vehicle frame X fwd / Y right / Z
down. The database stores the angles in radians.

Copying (Derek, 2026-11-29: change POS settings in Standby, not while navigating): put the POS in
Standby, resend its own current Message 20 / 22 with only these fields changed, check by reading
the POS back, save with Message 54 "save parameters" (value 1 only - other values restore old or
factory settings and are never sent), check again, then back to Navigate if it was navigating.
If anything fails the POS is left in Standby (never navigate with wrong lever arms).
"""
from __future__ import annotations

import datetime as dt
import math
import shutil
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .poscontrol import NAVIGATE, STANDBY, checksum_ok, nav_mode_message, send_message

MSG_GENERAL, MSG_AIDING = 20, 22
IMU_OFFSET, GNSS_OFFSET, ANGLES_OFFSET = 13, 25, 61
DMI_OFFSET = 14
TRANSACTION_OFFSET = 8
TRANSACTION = 1
MSG_SAVE, SAVE_TO_NVM = 54, 1
TOL_M = 0.01                  # warn when a lever arm differs by 1 cm or more (Derek, 2026-12-02)
TOL_DEG = 0.05                # warn when a mounting angle differs by 0.05 deg or more
FLOAT_SLACK = 1e-5            # float32 rounding: a value set exactly 1 cm off still counts as 1 cm
SQL_TIMEOUT_S = 15
SQL_LOGIN_TIMEOUT_S = 5
CONFIG_TABLE = "PoslvConfiguration"
CHECK_WAIT_S = 30.0           # time for the POS to report new values after a change / save
CHECK_POLL_S = 1.0
MODE_WAIT_S = 30.0            # time for the POS to report Standby / Navigate after the command
SQLCMD_GLOBS = [r"C:\Program Files\Microsoft SQL Server\Client SDK\ODBC\*\Tools\Binn\SQLCMD.EXE",
                r"C:\Program Files\Microsoft SQL Server\*\Tools\Binn\SQLCMD.EXE"]
FIELDS = [("imu", "Ref -> IMU lever arm", "m"), ("gnss", "Ref -> GNSS lever arm", "m"),
          ("dmi", "Ref -> DMI lever arm", "m"), ("angles", "IMU mounting angles", "deg")]

# check states (status.lever_check)
OK, MISMATCH, NO_DATABASE, WAITING, OFF = "ok", "mismatch", "no_database", "waiting", "off"
BYPASSED = "bypassed"         # database not reachable and the user chose to record anyway
# Status-light titles for the two lever-arm warnings. They never stop recording or collecting
# (Derek, 2026-12-02): ok_to_collect and a mark's green_whole_time ignore them.
MISMATCH_TITLE = "POS lever arms do not match the ARAN database"
NOT_CHECKED_TITLE = "Lever arms not checked"
WARN_TITLES = (MISMATCH_TITLE, NOT_CHECKED_TITLE)


class LeverError(RuntimeError):
    """Plain-language reason a database read or a copy failed."""


@dataclass
class Setup:
    imu: tuple[float, float, float]
    gnss: tuple[float, float, float]
    dmi: tuple[float, float, float]
    angles: tuple[float, float, float]      # degrees
    source: str = ""


def _f3(rec: bytes, offset: int) -> tuple[float, float, float]:
    return tuple(float(v) for v in struct.unpack_from("<3f", rec, offset))


def from_pos(msg20: bytes, msg22: bytes) -> Setup:
    return Setup(_f3(msg20, IMU_OFFSET), _f3(msg20, GNSS_OFFSET), _f3(msg22, DMI_OFFSET),
                 _f3(msg20, ANGLES_OFFSET), "POS")


def differences(db: Setup, pos: Setup) -> list[dict]:
    """Every value that differs: [{"field", "name", "axis", "database", "pos", "units"}]."""
    out = []
    for key, name, units in FIELDS:
        tol = TOL_DEG if units == "deg" else TOL_M
        for axis, a, b in zip("XYZ", getattr(db, key), getattr(pos, key)):
            if not abs(a - b) < tol - FLOAT_SLACK:
                out.append({"field": key, "name": name, "axis": axis, "database": a, "pos": b, "units": units})
    return out


def describe(diffs: list[dict]) -> str:
    return "; ".join(f"{d['name']} {d['axis']}: database {d['database']:.4f}, POS {d['pos']:.4f} {d['units']}"
                     for d in diffs)


# ---------------- database ----------------
def find_sqlcmd() -> str:
    exe = shutil.which("sqlcmd")
    if exe:
        return exe
    import glob
    for pattern in SQLCMD_GLOBS:
        hits = sorted(glob.glob(pattern))
        if hits:
            return hits[-1]
    return ""


def _sql(query: str, server: str, database: str = "master", runner=None) -> list[list[str]]:
    """Rows from sqlcmd (Windows sign-in, read-only queries)."""
    if runner is not None:
        return runner(query, database)
    exe = find_sqlcmd()
    if not exe:
        raise LeverError("SQL Server tools (sqlcmd) are not installed on this PC.")
    cmd = [exe, "-S", server, "-E", "-d", database, "-b", "-h", "-1", "-W", "-s", "|",
           "-l", str(SQL_LOGIN_TIMEOUT_S), "-Q", "SET NOCOUNT ON; " + query]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=SQL_TIMEOUT_S,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LeverError(f"Cannot run sqlcmd: {exc}") from exc
    if res.returncode != 0:
        msg = (res.stdout + res.stderr).strip().splitlines()
        raise LeverError("Cannot read the ARAN database: " + (msg[-1] if msg else f"sqlcmd code {res.returncode}"))
    return [line.split("|") for line in res.stdout.splitlines() if line.strip()]


def read_database(server: str = "localhost", runner=None) -> Setup:
    """Lever arms from the newest installed, enabled row of dbo.PoslvConfiguration in whichever database
    on this server has that table (ARAN59, ARAN69, ...)."""
    names = [r[0] for r in _sql("SELECT name FROM sys.databases WHERE database_id > 4 AND state = 0 "
                                "ORDER BY name", server, runner=runner)]
    found = [n for n in names if _sql(f"SELECT CASE WHEN OBJECT_ID('dbo.{CONFIG_TABLE}') IS NULL THEN 0 ELSE 1 END",
                                      server, n, runner)[0][0] == "1"]
    if not found:
        raise LeverError(f"No ARAN database with a {CONFIG_TABLE} table on {server}.")
    if len(found) > 1:
        raise LeverError(f"More than one ARAN database on {server} ({', '.join(found)}); cannot tell which to use.")
    # The table is a log of setting changes (Derek, 2026-12-02): the newest installed, enabled row is
    # the current setup. Rows saved at the same time (ARAN59 rows 27/28) -> the highest row number.
    rows = _sql("SELECT TOP 1 XImuLeverArm, YImuLeverArm, ZImuLeverArm, XGpsLeverArm, YGpsLeverArm, ZGpsLeverArm, "
                "XDmiLeverArm, YDmiLeverArm, ZDmiLeverArm, XAngle, YAngle, ZAngle, "
                f"CONVERT(varchar(19), TimeChanged, 120), IdPoslvConfiguration FROM dbo.{CONFIG_TABLE} "
                "WHERE Installed = 1 AND Enabled = 1 ORDER BY TimeChanged DESC, IdPoslvConfiguration DESC",
                server, found[0], runner)
    if not rows:
        raise LeverError(f"{found[0]}: no installed, enabled row in {CONFIG_TABLE}.")
    try:
        v = [float(x) for x in rows[0][:12]]
    except ValueError as exc:
        raise LeverError(f"{found[0]}: a lever arm in {CONFIG_TABLE} is empty or not a number.") from exc
    return Setup(tuple(v[0:3]), tuple(v[3:6]), tuple(v[6:9]), tuple(math.degrees(a) for a in v[9:12]),
                 f"{found[0]} ({CONFIG_TABLE} row {rows[0][13]}, changed {rows[0][12]})")


# ---------------- copy database -> POS ----------------
def _with_checksum(rec: bytes) -> bytes:
    m = bytearray(rec)
    struct.pack_into("<H", m, TRANSACTION_OFFSET, TRANSACTION)
    struct.pack_into("<H", m, len(m) - 4, 0)
    struct.pack_into("<H", m, len(m) - 4, -sum(struct.unpack(f"<{len(m) // 2}H", bytes(m))) & 0xFFFF)
    out = bytes(m)
    assert checksum_ok(out)
    return out


def patched(db: Setup, msg20: bytes, msg22: bytes) -> tuple[bytes, bytes]:
    """The POS's own Message 20 / 22 with only the lever arms and angles set from the database."""
    m20, m22 = bytearray(msg20), bytearray(msg22)
    struct.pack_into("<3f", m20, IMU_OFFSET, *db.imu)
    struct.pack_into("<3f", m20, GNSS_OFFSET, *db.gnss)
    struct.pack_into("<3f", m20, ANGLES_OFFSET, *db.angles)
    struct.pack_into("<3f", m22, DMI_OFFSET, *db.dmi)
    return _with_checksum(bytes(m20)), _with_checksum(bytes(m22))


def save_message() -> bytes:
    """Message 54 with Control = 1 (save to NVM). Nothing else is ever sent with this message."""
    body = b"$MSG" + struct.pack("<HHHBB", MSG_SAVE, 8, TRANSACTION, SAVE_TO_NVM, 0)
    return _with_checksum(body + b"\0\0$#")


def copy_to_pos(db: Setup, get_echo, host: str, port: int, backup_dir: Path, log=print,
                sender=send_message, wait_s: float = CHECK_WAIT_S, sleep=time.sleep,
                get_mode=lambda: None, mode_wait_s: float = MODE_WAIT_S) -> None:
    """Standby, copy, check, save, check again, back to Navigate (if it was navigating).
    get_echo() -> (msg20, msg22) as the POS reports them now (None if not seen recently);
    get_mode() -> the POS navigation mode it reports now (1 Standby, 2 Navigate, None unknown).
    Raises LeverError with a plain reason if anything fails (the POS is then left in Standby)."""
    m20, m22 = get_echo()
    if not (m20 and m22):
        raise LeverError("The POS is not reporting its setup (Messages 20 and 22). Is it on and connected?")
    was = get_mode()
    if was not in (STANDBY, NAVIGATE):
        raise LeverError("The POS is not reporting its navigation mode. Is it on and connected?")
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    for mid, rec in ((MSG_GENERAL, m20), (MSG_AIDING, m22)):
        (backup_dir / f"pos_msg{mid}_{stamp}.bin").write_bytes(rec)
    log(f"POS setup before the copy saved in {backup_dir} ({stamp}). Was: {describe_setup(from_pos(m20, m22))}")
    if was == NAVIGATE:
        log("Putting the POS in Standby for the change: " + sender(host, port, nav_mode_message(STANDBY)))
        _wait_mode(get_mode, STANDBY, mode_wait_s, sleep)
    log("The POS is in Standby.")
    try:
        new20, new22 = patched(db, m20, m22)
        for mid, msg in ((MSG_GENERAL, new20), (MSG_AIDING, new22)):
            log(f"Sending Message {mid} to {host}:{port}: " + sender(host, port, msg))
        _wait_match(db, get_echo, wait_s, sleep, "after sending the database values")
        log("Check 1: the POS reports the database values.")
        log("Saving in the POS (Message 54 save): " + sender(host, port, save_message()))
        sleep(CHECK_POLL_S * 3)
        _wait_match(db, get_echo, wait_s, sleep, "after saving")
        log("Check 2 after saving: the POS still reports the database values.")
    except LeverError as exc:
        raise LeverError(f"{exc} The POS is left in Standby.") from exc
    if was == NAVIGATE:
        log("Back to Navigate: " + sender(host, port, nav_mode_message(NAVIGATE)))
        _wait_mode(get_mode, NAVIGATE, mode_wait_s, sleep)
        log("The POS is navigating again. It now aligns again (stay parked, then drive).")
    log("Copy done.")


def _wait_mode(get_mode, mode: int, wait_s: float, sleep) -> None:
    end = time.monotonic() + wait_s
    while get_mode() != mode:
        if time.monotonic() >= end:
            name = "Standby" if mode == STANDBY else "Navigate"
            raise LeverError(f"The POS did not go to {name} within {wait_s:.0f} s."
                             + (" Nothing was changed." if mode == STANDBY else
                                " The lever arms were copied and saved; start navigation in POSView."))
        sleep(CHECK_POLL_S)


def _wait_match(db: Setup, get_echo, wait_s: float, sleep, when: str) -> None:
    end, diffs = time.monotonic() + wait_s, None
    while True:
        m20, m22 = get_echo()
        if m20 and m22:
            diffs = differences(db, from_pos(m20, m22))
            if not diffs:
                return
        if time.monotonic() >= end:
            raise LeverError(f"The POS does not report the database values {when}: "
                             + (describe(diffs) if diffs else "no setup report from the POS"))
        sleep(CHECK_POLL_S)


def describe_setup(s: Setup) -> str:
    r = lambda v: ", ".join(f"{x:.4f}" for x in v)
    return f"IMU {r(s.imu)}; GNSS {r(s.gnss)}; DMI {r(s.dmi)}; angles {r(s.angles)} deg"


# ---------------- live check ----------------
DB_REFRESH_S = 60.0           # re-read the database this often
SETUP_STALE_S = 10.0          # POS setup reports older than this are not used


def pos_echo(s, now: float | None = None):
    """(msg20, msg22) from a LiveStatus if both were reported recently, else (None, None)."""
    now = time.time() if now is None else now
    if s.msg20 and s.msg22 and now - s.msg20_time <= SETUP_STALE_S and now - s.msg22_time <= SETUP_STALE_S:
        return s.msg20, s.msg22
    return None, None


class LeverWatch:
    """Called about once a second with the latest status (display listener thread): keeps the
    database values fresh (read in a background thread) and writes the comparison into
    status.lever_check / lever_detail / lever_diffs."""

    def __init__(self, enabled_fn, server_fn, log=print, reader=read_database, clock=time.time):
        self.enabled_fn, self.server_fn, self.log, self.reader, self.clock = enabled_fn, server_fn, log, reader, clock
        self.db: Setup | None = None
        self.db_error = ""
        self._read_at = -1e18
        self._thread = None
        self._last_state = None
        self.bypass = False           # user said "record anyway" while the database cannot be read

    def refresh(self):
        """Read the database again now (e.g. after someone fixed it)."""
        self._read_at = -1e18

    def _read(self):
        try:
            self.db, self.db_error = self.reader(self.server_fn()), ""
        except LeverError as exc:
            self.db, self.db_error = None, str(exc)

    def update(self, s) -> str:
        import threading
        now = self.clock()
        if not self.enabled_fn():
            state, detail, diffs = OFF, "Lever-arm check is off (Settings).", []
        else:
            if now - self._read_at >= DB_REFRESH_S and not (self._thread and self._thread.is_alive()):
                self._read_at = now
                self._thread = threading.Thread(target=self._read, daemon=True)
                self._thread.start()
            m20, m22 = pos_echo(s, now)
            if self.db is None and self.db_error:
                state = BYPASSED if self.bypass else NO_DATABASE
                detail, diffs = self.db_error + (" Recording anyway (user chose to)." if self.bypass else ""), []
            elif self.db is None or not m20:
                state, detail, diffs = WAITING, "Waiting for the ARAN database and the POS setup.", []
            else:
                diffs = differences(self.db, from_pos(m20, m22))
                state = MISMATCH if diffs else OK
                detail = describe(diffs) if diffs else f"POS matches {self.db.source}."
        s.lever_check, s.lever_detail, s.lever_diffs = state, detail, diffs
        if (state, detail) != self._last_state and state != WAITING:
            self._last_state = (state, detail)
            self.log({OK: "Lever arms: ", MISMATCH: "LEVER ARMS DO NOT MATCH the ARAN database: ",
                      NO_DATABASE: "Lever arms not checked: ", BYPASSED: "Lever arms not checked: ",
                      OFF: ""}[state] + detail)
        return state
