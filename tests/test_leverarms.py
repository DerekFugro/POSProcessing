"""POS lever arms vs the ARAN database (posproc/leverarms.py), on made-up messages."""
import math
import struct
import time

import pytest

from posproc import leverarms as la
from posproc import poscontrol as pc
from posproc.display import Health, record_status
from posproc.logger import LiveStatus

DB = la.Setup((-4.74604, 0.368, -0.835152), (-6.19597, -0.814121, -3.09098), (-4.86491, -0.887882, 0.359969),
              (0.146104, -1.485061, 0.0), "TEST")
MSG20_LEN, MSG22_LEN = 92, 60          # as sent by the ARAN59 POS


def _msg(mid, length, fields):
    m = bytearray(length)
    m[0:4] = b"$MSG"
    struct.pack_into("<HHH", m, 4, mid, length - 8, 0xFFFF)
    m[12] = 0x5A                                            # some other setting that must survive
    for offset, v in fields:
        struct.pack_into("<3f", m, offset, *v)
    m[-2:] = b"$#"
    struct.pack_into("<H", m, length - 4, -sum(struct.unpack(f"<{length // 2}H", bytes(m))) & 0xFFFF)
    return bytes(m)


def _pos(setup):
    return (_msg(20, MSG20_LEN, [(la.IMU_OFFSET, setup.imu), (la.GNSS_OFFSET, setup.gnss),
                                 (la.ANGLES_OFFSET, setup.angles)]),
            _msg(22, MSG22_LEN, [(la.DMI_OFFSET, setup.dmi)]))


def _changed(**kw):
    d = dict(imu=DB.imu, gnss=DB.gnss, dmi=DB.dmi, angles=DB.angles)
    d.update(kw)
    return la.Setup(**d)


def test_matching_pos_has_no_differences():
    assert la.differences(DB, la.from_pos(*_pos(DB))) == []


def test_differences_listed_per_value():
    pos = _changed(gnss=(0.0, 0.0, 0.0), dmi=(-4.86491, -0.887882, 0.375))
    d = la.differences(DB, la.from_pos(*_pos(pos)))
    assert [(x["field"], x["axis"]) for x in d] == [("gnss", "X"), ("gnss", "Y"), ("gnss", "Z"), ("dmi", "Z")]
    assert "Ref -> GNSS lever arm X: database -6.1960, POS 0.0000 m" in la.describe(d)


def _gnss_z_off(dz):
    z = struct.unpack("<f", struct.pack("<f", DB.gnss[2] + dz))[0]          # as the POS stores it
    return la.differences(DB, la.from_pos(*_pos(_changed(gnss=(DB.gnss[0], DB.gnss[1], z)))))


def test_warns_from_one_centimetre():
    # 2026-12-02 (Derek): 0.5 mm was too tight - warn from 1 cm / 0.05 deg
    assert _gnss_z_off(0.009) == []
    assert _gnss_z_off(-0.009) == []
    assert _gnss_z_off(0.010) != []                       # exactly 1 cm, even after float32 rounding
    assert _gnss_z_off(-0.010) != []
    assert _gnss_z_off(0.25) != []


def test_mounting_angle_tolerance():
    def off(da):
        a = struct.unpack("<f", struct.pack("<f", DB.angles[1] + da))[0]
        return la.differences(DB, la.from_pos(*_pos(_changed(angles=(DB.angles[0], a, DB.angles[2])))))
    assert off(0.04) == [] and off(0.05) != []


def test_save_message_is_exactly_what_was_tested_on_the_truck():
    # sent to ARAN59 on 2026-11-29, POS replied "accepted"; value 1 = save (2/3 restore - never sent)
    assert la.save_message() == bytes.fromhex("24 4d 53 47 36 00 08 00 01 00 01 00 25 48 24 23")


def test_patched_changes_only_the_lever_arms():
    old20, old22 = _pos(_changed(gnss=(0.0, 0.0, 0.0), dmi=(1.0, 2.0, 3.0)))
    new20, new22 = la.patched(DB, old20, old22)
    assert pc.checksum_ok(new20) and pc.checksum_ok(new22)
    assert la.differences(DB, la.from_pos(new20, new22)) == []
    assert new20[12] == 0x5A and len(new20) == MSG20_LEN and len(new22) == MSG22_LEN
    assert struct.unpack_from("<H", new20, la.TRANSACTION_OFFSET)[0] == la.TRANSACTION


def _runner(dbs, rows):
    def run(query, database):
        if "sys.databases" in query:
            return [[n] for n in dbs]
        if "OBJECT_ID" in query:
            return [["1" if database in rows else "0"]]
        return rows[database]
    return run


def _row(setup, angles_rad):
    return [str(v) for v in (*setup.imu, *setup.gnss, *setup.dmi, *angles_rad)] + ["2026-11-16 12:43:35", "28"]


def test_read_database_finds_the_aran_database_and_converts_angles():
    rad = [math.radians(a) for a in DB.angles]
    s = la.read_database(runner=_runner(["ARAN59", "Other"], {"ARAN59": [_row(DB, rad)]}))
    assert la.differences(DB, s) == [] and s.source.startswith("ARAN59") and "row 28" in s.source


def test_read_database_asks_for_the_newest_row_only():
    """The table is a log: one row, newest time first, highest row number when times tie."""
    seen = []
    rad = [math.radians(a) for a in DB.angles]
    run = _runner(["ARAN59"], {"ARAN59": [_row(DB, rad)]})
    la.read_database(runner=lambda q, d: seen.append(q) or run(q, d))
    q = seen[-1]
    assert "TOP 1" in q and "ORDER BY TimeChanged DESC, IdPoslvConfiguration DESC" in q


@pytest.mark.parametrize("dbs, rows, text", [
    (["Other"], {}, "No ARAN database"),
    (["A", "B"], {"A": [], "B": []}, "More than one"),
    (["ARAN59"], {"ARAN59": []}, "no installed, enabled row"),
])
def test_read_database_errors(dbs, rows, text):
    with pytest.raises(la.LeverError, match=text):
        la.read_database(runner=_runner(dbs, rows))


class _FakePos:
    """Echoes what was sent (like the POS): setup messages unless it ignores changes, and the
    navigation mode unless it is stuck."""
    def __init__(self, setup, mode=pc.NAVIGATE, ignore=False, stuck=False):
        self.m20, self.m22 = _pos(setup)
        self.mode, self.ignore, self.stuck, self.sent = mode, ignore, stuck, []

    def echo(self):
        return self.m20, self.m22

    def get_mode(self):
        return self.mode

    def send(self, host, port, msg):
        self.sent.append(msg)
        if msg[4] == 50 and not self.stuck:
            self.mode = msg[10]
        if not self.ignore and msg[4] == 20:
            self.m20 = msg
        if not self.ignore and msg[4] == 22:
            self.m22 = msg
        return "no reply"

    def ids(self):
        """Message ids sent, with the mode for Message 50: e.g. ['50:1', 20, 22, 54, '50:2']."""
        return [f"50:{m[10]}" if m[4] == 50 else m[4] for m in self.sent]


def _copy(pos, tmp_path, logs=None, wait_s=1):
    la.copy_to_pos(DB, pos.echo, "10.0.0.1", 5601, tmp_path, log=(logs.append if logs is not None else lambda m: None),
                   sender=pos.send, wait_s=wait_s, sleep=lambda s: None, get_mode=pos.get_mode, mode_wait_s=wait_s)


def test_copy_standby_change_check_save_check_navigate(tmp_path):
    pos, logs = _FakePos(_changed(gnss=(0.0, 0.0, 0.0))), []
    _copy(pos, tmp_path, logs)
    assert pos.ids() == ["50:1", 20, 22, 54, "50:2"]              # Standby first, Navigate last
    assert pos.sent[3] == la.save_message()
    assert la.differences(DB, la.from_pos(*pos.echo())) == [] and pos.mode == pc.NAVIGATE
    assert len(list(tmp_path.glob("pos_msg*.bin"))) == 2         # setup before the copy kept
    assert any("Check 2" in m for m in logs)


def test_copy_when_already_in_standby_stays_in_standby(tmp_path):
    pos = _FakePos(_changed(gnss=(0.0, 0.0, 0.0)), mode=pc.STANDBY)
    _copy(pos, tmp_path)
    assert pos.ids() == [20, 22, 54] and pos.mode == pc.STANDBY


def test_copy_fails_without_saving_and_leaves_standby(tmp_path):
    pos = _FakePos(_changed(gnss=(0.0, 0.0, 0.0)), ignore=True)
    with pytest.raises(la.LeverError, match="after sending the database values.*left in Standby"):
        _copy(pos, tmp_path, wait_s=0)
    assert pos.ids() == ["50:1", 20, 22] and pos.mode == pc.STANDBY   # no save, no Navigate


def test_copy_changes_nothing_if_pos_will_not_go_to_standby(tmp_path):
    pos = _FakePos(_changed(gnss=(0.0, 0.0, 0.0)), stuck=True)
    with pytest.raises(la.LeverError, match="did not go to Standby.*Nothing was changed"):
        _copy(pos, tmp_path, wait_s=0)
    assert pos.ids() == ["50:1"]


def test_copy_needs_the_pos_mode(tmp_path):
    pos = _FakePos(_changed(gnss=(0.0, 0.0, 0.0)), mode=None)
    with pytest.raises(la.LeverError, match="navigation mode"):
        _copy(pos, tmp_path)
    assert pos.sent == []


def test_keeper_paused_sends_nothing_and_light_says_why():
    sent = []
    k = pc.NavKeeper(lambda: "10.0.0.1", lambda: True, log=lambda m: None,
                     sender=lambda h, p, stop=None: sent.append(h) or "")
    k.paused = True
    s = LiveStatus(source_ip="10.0.0.1", nav_mode=pc.STANDBY, nav_mode_time=time.time())
    assert k.update(s) == pc.PAUSED and sent == []
    assert record_status(s, 0.5, 60, now=time.time())[1] == "Changing the POS lever arms..."


def _watch(reader, enabled=True):
    w = la.LeverWatch(lambda: enabled, lambda: "localhost", log=lambda m: None, reader=reader)
    return w


def _status_with(setup):
    s = LiveStatus()
    s.msg20, s.msg22 = _pos(setup)
    s.msg20_time = s.msg22_time = time.time()
    return s


def _run(w, s):
    w.update(s)
    if w._thread:
        w._thread.join(2)
    return w.update(s)


def test_watch_states():
    assert _run(_watch(lambda server: DB), _status_with(DB)) == la.OK
    assert _run(_watch(lambda server: DB), _status_with(_changed(gnss=(0, 0, 0)))) == la.MISMATCH

    def broken(server):
        raise la.LeverError("Cannot read the ARAN database: login failed")
    w = _watch(broken)
    s = _status_with(DB)
    assert _run(w, s) == la.NO_DATABASE and "login failed" in s.lever_detail
    w.bypass = True
    assert w.update(s) == la.BYPASSED
    assert _run(_watch(lambda server: DB, enabled=False), _status_with(DB)) == la.OFF


def test_navigate_still_sent_while_lever_arms_mismatch():
    # 2026-12-02 (Derek): a lever-arm mismatch only warns - it does not stop Navigate
    sent = []
    k = pc.NavKeeper(lambda: "10.0.0.1", lambda: True, log=lambda m: None,
                     sender=lambda h, p, stop=None: sent.append(h) or "")
    s = LiveStatus(nav_mode=pc.STANDBY, nav_mode_time=time.time(), lever_check=la.MISMATCH)
    k.update(s)
    k._thread.join(2)
    assert sent == ["10.0.0.1"]


def _ready(**kw):
    now = time.time()
    s = LiveStatus(source_ip="10.0.0.1", nav_time=now, align=0, time_type=2, gnss_status="OmniSTAR", nsv=20,
                   rms_neu=(0.1, 0.1, 0.1))
    for k, v in kw.items():
        setattr(s, k, v)
    return s, now


def test_mismatch_is_an_orange_warning_only():
    s, now = _ready(lever_check=la.MISMATCH, lever_detail="GNSS Z differs")
    level, title, detail = record_status(s, 0.5, 60, now=now)
    assert level == Health.WARN and "do not match" in title and "GNSS Z differs" in detail
    assert "carries on" in detail
    s, now = _ready(lever_check=la.MISMATCH, align=4)          # a real problem still shows first
    assert record_status(s, 0.5, 60, now=now)[1] == "Wait - POS is aligning"
    s, now = _ready(lever_check=la.NO_DATABASE, lever_detail="Cannot read the ARAN database.")
    assert record_status(s, 0.5, 60, now=now)[:2] == (Health.WARN, "Lever arms not checked")


def test_mark_stays_green_through_a_lever_warning():
    from posproc.marks import _Stats
    st = _Stats()
    row = {"time1_s": 1.0, "roll_deg": 0.0, "pitch_deg": 0.0, "heading_deg": 0.0}
    st.add(row, "green", "POS ready")
    st.add(row, "orange", la.MISMATCH_TITLE)
    st.add(row, "orange", la.NOT_CHECKED_TITLE)
    out = st.summary(3)
    assert out["green_whole_time"] and out["worst_light"] == "orange"   # still reported, not counted
    st.add(row, "orange", "Wait - POS is aligning")
    assert not st.summary(4)["green_whole_time"]
