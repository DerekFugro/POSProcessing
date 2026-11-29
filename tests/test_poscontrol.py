"""Switching a POS in Standby to Navigate (posproc/poscontrol.py)."""
import socket
import struct
import threading
import time

from posproc import poscontrol as pc
from posproc.display import Health, record_status
from posproc.logger import LiveStatus, _StreamWatcher

# Message 50 echo as sent by the ARAN59 POS on 2026-11-29 (Standby, transaction 0xFFFF)
POS_ECHO_STANDBY = bytes.fromhex("24 4d 53 47 32 00 08 00 ff ff 01 00 2b 48 24 23")


def test_message_matches_the_pos_echo_byte_for_byte():
    assert pc.nav_mode_message(pc.STANDBY, 0xFFFF) == POS_ECHO_STANDBY
    nav = pc.nav_mode_message(pc.NAVIGATE)
    assert len(nav) == 16 and pc.checksum_ok(nav) and nav[10] == pc.NAVIGATE


def test_watcher_reads_mode_from_echo():
    w = _StreamWatcher()
    w.feed(b"junk" + POS_ECHO_STANDBY)
    assert w.status.nav_mode == pc.STANDBY and w.status.nav_mode_time > 0


def _ack(code):
    body = b"$MSG" + struct.pack("<HHHHHB", 0, 44, 1, 50, code, 0) + b"\0" * 32 + b"\0"
    chk = -(sum(struct.unpack(f"<{len(body) // 2}H", body)) + struct.unpack("<H", b"$#")[0]) & 0xFFFF
    return body + struct.pack("<H", chk) + b"$#"


def test_parse_ack():
    a = _ack(1)
    assert len(a) == pc.ACK_LENGTH and pc.checksum_ok(a)
    assert pc.parse_ack(b"xx" + a) == (50, 1)


def _server(port_box, got, reply=b"", delay=0.0):
    def run():
        time.sleep(delay)                                   # port closed until then -> client retries
        srv = socket.socket()
        srv.bind(("127.0.0.1", port_box[0]))
        srv.listen(1)
        conn, _ = srv.accept()
        got.append(conn.recv(64))
        conn.sendall(reply)
        conn.close()
        srv.close()
    return threading.Thread(target=run, daemon=True)


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_send_navigate_retries_busy_port_and_reads_reply(monkeypatch):
    monkeypatch.setattr(pc, "CONNECT_RETRY_GAP_S", 0.1)
    port, got = _free_port(), []
    t = _server([port], got, reply=_ack(1), delay=0.5)
    t.start()
    result = pc.send_navigate("127.0.0.1", port, retry_s=5)
    t.join(5)
    assert got == [pc.nav_mode_message(pc.NAVIGATE)]
    assert "accepted" in result


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _keeper(enabled=True):
    clock, sent, logs = _Clock(), [], []
    k = pc.NavKeeper(lambda: "10.0.0.1", lambda: enabled, log=logs.append,
                     sender=lambda host, port, stop=None: sent.append(host) or "no reply", clock=clock)
    return k, clock, sent, logs


def _status(mode, clock):
    s = LiveStatus()
    s.nav_mode, s.nav_mode_time = mode, clock.t
    return s


def _tick(k, s, clock, dt):
    clock.t += dt
    s.nav_mode_time = clock.t                              # the POS keeps reporting its mode
    state = k.update(s)
    if k._thread:
        k._thread.join(2)
    return state


def test_standby_sends_navigate_once_then_waits():
    k, clock, sent, _ = _keeper()
    s = _status(pc.STANDBY, clock)
    assert _tick(k, s, clock, 0) == pc.SWITCHING and sent == ["10.0.0.1"]
    for _ in range(int(pc.CONFIRM_S) - 2):
        assert _tick(k, s, clock, 1) == pc.SWITCHING
    assert sent == ["10.0.0.1"]                            # no second command while waiting


def test_gives_up_after_two_tries_then_retries_later():
    k, clock, sent, logs = _keeper()
    s = _status(pc.STANDBY, clock)
    _tick(k, s, clock, 0)
    _tick(k, s, clock, pc.CONFIRM_S + 1)                   # try 2
    assert len(sent) == 2
    assert _tick(k, s, clock, pc.CONFIRM_S + 1) == pc.FAILED
    assert any("POSView" in m for m in logs)
    assert _tick(k, s, clock, pc.RETRY_AFTER_FAIL_S + 1) == pc.SWITCHING and len(sent) == 3


def test_navigate_resets_and_drop_back_to_standby_switches_again():
    k, clock, sent, _ = _keeper()
    s = _status(pc.STANDBY, clock)
    _tick(k, s, clock, 0)
    s.nav_mode = pc.NAVIGATE
    assert _tick(k, s, clock, 5) == pc.IDLE and k.tries == 0
    s.nav_mode = pc.STANDBY                                 # POS reset mid-run
    assert _tick(k, s, clock, 100) == pc.SWITCHING and len(sent) == 2


def test_nothing_sent_when_off_or_mode_unknown():
    k, clock, sent, _ = _keeper(enabled=False)
    assert _tick(k, _status(pc.STANDBY, clock), clock, 0) == pc.IDLE
    k2, clock2, sent2, _ = _keeper()
    s = _status(pc.STANDBY, clock2)
    clock2.t += pc.MODE_STALE_S + 1                        # old mode report: not trusted
    assert k2.update(s) == pc.IDLE
    assert sent == [] and sent2 == []


def test_light_shows_standby_states():
    now = time.time()
    s = LiveStatus(source_ip="10.0.0.1", nav_mode=pc.STANDBY, nav_mode_time=now)
    assert record_status(s, 0.5, 60, now=now)[:2] == (Health.BAD, "POS in Standby")
    s.nav_switch = pc.SWITCHING
    assert record_status(s, 0.5, 60, now=now)[:2] == (Health.WARN, "Starting POS navigation...")
    s.nav_switch = pc.FAILED
    assert record_status(s, 0.5, 60, now=now)[:2] == (Health.BAD, "Could not start POS navigation")
    s.nav_switch, s.nav_mode = pc.IDLE, pc.NAVIGATE         # just switched: no position yet
    assert record_status(s, 0.5, 60, now=now)[:2] == (Health.WARN, "Starting POS navigation...")
