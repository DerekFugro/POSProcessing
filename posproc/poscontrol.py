"""Keep the POS navigating: if it reports Standby, send it Message 50 "Navigate".

The keeper only ever sends Navigate. The only other messages the app sends to the POS (control
port TCP 5601) come from leverarms.copy_to_pos, after a person confirms a lever-arm copy:
Standby, Messages 20 / 22, save, Navigate; the keeper is paused while that runs. Format from the Applanix V6 ICD (PUBS-ICD-003259, Table 79), checked
2026-11-29 against the POS's own Message 50 echo (byte for byte) and on the ARAN59 POS: Navigate
and Standby both switched, seen in the echo and in Group 1 starting/stopping.

Findings on the ARAN59 POS (2026-11-29):
- The control port takes one client at a time and frees it up to ~30 s after a close, so the
  connection is retried.
- The Acknowledge reply (Message 0) came back 1 time in 4; the switch is judged from the mode
  the POS reports about once a second (Message 50 echo on the display and logging ports).
"""
from __future__ import annotations

import socket
import struct
import threading
import time

CONTROL_PORT = 5601
STANDBY, NAVIGATE = 1, 2
MODE_NAMES = {0: "no operation", STANDBY: "Standby", NAVIGATE: "Navigate"}
MSG_ID_NAV_MODE = 50
NAV_MODE_BYTE_COUNT = 8
TRANSACTION = 1
CONNECT_TIMEOUT_S = 5.0
CONNECT_RETRY_S = 90.0        # keep trying a busy control port this long
CONNECT_RETRY_GAP_S = 3.0
ACK_WAIT_S = 5.0
ACK_LENGTH = 52
CONFIRM_S = 60.0              # time for the POS to report Navigate after the command
MAX_TRIES = 2                 # then give up (red light) ...
RETRY_AFTER_FAIL_S = 600.0    # ... and try again this much later
MODE_STALE_S = 5.0            # a mode report older than this is not trusted
ACK_CODES = {0: "not applicable", 1: "accepted", 2: "accepted (too long)", 3: "accepted (too short)",
             4: "parameter error", 5: "not applicable in current state", 6: "data not available",
             7: "message start error", 8: "message end error", 9: "byte count error", 10: "checksum error"}

LEVER_MISMATCH = "mismatch"   # leverarms.MISMATCH (not imported: leverarms imports this module)

# what the keeper is doing, for the status light
IDLE, SWITCHING, FAILED = "", "switching", "failed"
PAUSED = "paused"             # a lever-arm copy is running: the POS is in Standby on purpose


def checksum_ok(message: bytes) -> bool:
    """POS rule: the 16-bit sum of all byte pairs of the whole message is zero."""
    return len(message) % 2 == 0 and sum(struct.unpack(f"<{len(message) // 2}H", message)) % 65536 == 0


def nav_mode_message(mode: int, transaction: int = TRANSACTION) -> bytes:
    """Message 50 Navigation mode control: 16 bytes."""
    body = b"$MSG" + struct.pack("<HHHBB", MSG_ID_NAV_MODE, NAV_MODE_BYTE_COUNT, transaction, mode, 0)
    end = b"$#"
    chk = -(sum(struct.unpack("<6H", body)) + struct.unpack("<H", end)[0]) & 0xFFFF
    return body + struct.pack("<H", chk) + end


def parse_ack(buf: bytes) -> tuple[int, int] | None:
    """(message id acknowledged, response code) from a Message 0 in buf, or None."""
    i = buf.find(b"$MSG\x00\x00")
    if i < 0 or len(buf) < i + ACK_LENGTH:
        return None
    _trans, rid, code = struct.unpack_from("<HHH", buf, i + 8)
    return rid, code


def send_message(host: str, port: int, message: bytes, retry_s: float = CONNECT_RETRY_S,
                 stop: threading.Event | None = None) -> str:
    """Send one control message. Returns a plain-language result for the log. Raises OSError if
    the control port could not be reached within retry_s (it takes one client at a time)."""
    t0 = time.monotonic()
    while True:
        try:
            sock = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S)
            break
        except OSError:
            if time.monotonic() - t0 > retry_s or (stop and stop.is_set()):
                raise
            time.sleep(CONNECT_RETRY_GAP_S)
    with sock:
        sock.sendall(message)
        sock.settimeout(1.0)
        buf, end = b"", time.monotonic() + ACK_WAIT_S
        while time.monotonic() < end:
            try:
                data = sock.recv(4096)
            except socket.timeout:
                continue
            if not data:
                break
            buf += data
            ack = parse_ack(buf)
            if ack:
                return f"POS replied: {ACK_CODES.get(ack[1], f'code {ack[1]}')}"
    return "no reply from the POS (normal for this POS; checking what it reports instead)"


def send_navigate(host: str, port: int = CONTROL_PORT, retry_s: float = CONNECT_RETRY_S,
                  stop: threading.Event | None = None) -> str:
    """Send Navigate once (see send_message)."""
    return send_message(host, port, nav_mode_message(NAVIGATE), retry_s, stop)


class NavKeeper:
    """Called about once a second with the latest status (display listener thread). When the
    POS reports Standby and switching is enabled, sends Navigate in a background thread, then
    waits for the POS to report Navigate. Writes its state into status.nav_switch."""

    def __init__(self, host_fn, enabled_fn, port: int = CONTROL_PORT, log=print, sender=send_navigate,
                 clock=time.time):
        self.host_fn, self.enabled_fn, self.port, self.log = host_fn, enabled_fn, port, log
        self.sender, self.clock = sender, clock
        self.tries = 0
        self.sent_at = 0.0            # when the last command finished sending (0 = none waiting)
        self.failed_at = 0.0
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.paused = False           # set while a lever-arm copy has the POS in Standby on purpose

    def stop(self):
        self._stop.set()

    @property
    def sending(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def update(self, s) -> str:
        now = self.clock()
        state = self._step(s, now)
        s.nav_switch = state
        return state

    def _step(self, s, now: float) -> str:
        if self.paused:
            self.tries, self.sent_at, self.failed_at = 0, 0.0, 0.0
            return PAUSED
        fresh = s.nav_mode_time and now - s.nav_mode_time <= MODE_STALE_S
        if not self.enabled_fn():
            self.tries, self.sent_at, self.failed_at = 0, 0.0, 0.0
            return IDLE
        if fresh and s.nav_mode == NAVIGATE:
            if self.tries:
                self.log("POS is in Navigate mode now.")
            self.tries, self.sent_at, self.failed_at = 0, 0.0, 0.0
            return IDLE
        if not (fresh and s.nav_mode == STANDBY):
            return SWITCHING if self.sending else IDLE        # mode unknown: send nothing
        if getattr(s, "lever_check", "") == LEVER_MISMATCH:
            return IDLE                                       # never start navigating with wrong lever arms
        if self.sending or (self.sent_at and now - self.sent_at < CONFIRM_S):
            return SWITCHING
        if self.tries >= MAX_TRIES:
            if not self.failed_at:
                self.failed_at = now
                self.log(f"POS still in Standby after {MAX_TRIES} tries - start navigation in POSView. "
                         f"Trying again in {RETRY_AFTER_FAIL_S / 60:.0f} minutes.")
            if now - self.failed_at < RETRY_AFTER_FAIL_S:
                return FAILED
            self.tries, self.failed_at = 0, 0.0
        host = self.host_fn()
        if not host:
            return IDLE
        self.tries += 1
        self.sent_at = 0.0
        self.log(f"POS is in Standby - sending Navigate to {host}:{self.port} (try {self.tries} of {MAX_TRIES}).")
        self._thread = threading.Thread(target=self._send, args=(host,), daemon=True)
        self._thread.start()
        return SWITCHING

    def _send(self, host: str):
        try:
            self.log(self.sender(host, self.port, stop=self._stop))
        except OSError as exc:
            self.log(f"Could not reach the POS control port {host}:{self.port}: {exc}")
        self.sent_at = self.clock()
