"""2026-11-29 field fixes: app log file, drive problems while recording, POS time warning,
processing waiting recordings, known points."""
import datetime as dt
import os
import time
from pathlib import Path
from types import SimpleNamespace

from posproc import applog, knownpts, pending
from posproc.display import Health, record_status
from posproc.logger import LiveStatus, PcsLogger
from posproc.marks import MarkRecorder


# ---------- app log ----------
def test_applog_daily_file_session_copy_and_prune(tmp_path):
    old = tmp_path / "logs" / "POSProcessing_20250101.log"
    old.parent.mkdir()
    old.write_text("old")
    keep = tmp_path / "logs" / "POSProcessing_20261120.log"
    keep.write_text("recent")
    clock = lambda: dt.datetime(2026, 11, 29, 13, 5, 7)
    log = applog.AppLog(tmp_path / "logs", clock=clock)
    assert not old.exists() and keep.exists()                 # older than 90 days removed
    session = tmp_path / "SurveyorPOS_20261129_130500"
    session.mkdir()
    log.start_session(session)
    log.write("pos", "Lever arms: POS matches ARAN59\nsecond line")
    log.end_session()
    log.write("record", "after the recording")
    day = (tmp_path / "logs" / "POSProcessing_20261129.log").read_text(encoding="utf-8").splitlines()
    assert day == ["2026-11-29 13:05:07 [pos] Lever arms: POS matches ARAN59",
                   "2026-11-29 13:05:07 [pos] second line",
                   "2026-11-29 13:05:07 [record] after the recording"]
    assert (session / "app_log.txt").read_text(encoding="utf-8").count("\n") == 2   # only while recording


def test_applog_never_raises_on_a_missing_drive(tmp_path):
    log = applog.AppLog(tmp_path / "logs")
    log.start_session(Path("Q:/no/such/drive"))
    log.write("record", "still fine")
    assert (tmp_path / "logs").exists()


# ---------- drive unplugged / full ----------
class _BadFile:
    def write(self, data):
        raise OSError(19, "The media is write protected or the drive is gone")

    def tell(self):
        return 0

    def close(self):
        raise OSError(19, "gone")


def test_drive_gone_keeps_connection_then_resumes(tmp_path):
    lg = PcsLogger("10.0.0.1", tmp_path, log=lambda m: None)
    lg._new_session()
    lg._fh = _BadFile()
    lg._wait_record = False                                   # already writing
    lg._write(b"abc")                                         # must not raise
    s = lg.watch.status
    assert s.write_error and s.lost_bytes == 3
    lg._write(b"de")
    assert s.lost_bytes == 5
    level, title, _ = record_status(LiveStatus(), 0.5, 60, recording=True, log=s)
    assert level == Health.BAD and "cannot write" in title
    assert s.write_error in lg._warnings(60, s)
    lg._try_resume()                                          # drive back
    assert not s.write_error
    rec = _record(1, 40)
    lg._write(b"fgh" + rec)                                   # the new file starts at a record
    lg._close_file()
    assert Path(s.files[-1]).read_bytes() == rec
    assert s.files[-1].endswith(".000")


# ---------- files split only between records (POSPac MMS reads each file like the USB logs) ----------
def _record(rid, length, tag=b"$GRP"):
    """A record of the given total length: tag, id, byte count (= length - 8), filler, "$#"."""
    import struct
    return tag + struct.pack("<HH", rid, length - 8) + bytes(length - 10) + b"$#"


def _records_in(path):
    import struct
    b, i, out = Path(path).read_bytes(), 0, 0
    while i < len(b):
        assert b[i:i + 4] in (b"$GRP", b"$MSG"), f"{path} has a broken record at byte {i}"
        i += 8 + struct.unpack_from("<H", b, i + 6)[0]
        assert b[i - 2:i] == b"$#"
        out += 1
    assert i == len(b), f"{path} ends inside a record"
    return out


def test_files_split_only_between_records(tmp_path):
    lg = PcsLogger("10.0.0.1", tmp_path, file_size=1000, log=lambda m: None)
    stream = b"".join(_record(g, n, t) for g, n, t in [(1, 140, b"$GRP"), (2, 88, b"$GRP"),
                                                       (50, 16, b"$MSG"), (10001, 300, b"$GRP")] * 40)
    lead = _record(3, 120)[50:]                               # joined mid-record: dropped
    data = lead + stream
    for k in range(0, len(data), 97):                         # odd chunk sizes cut records anywhere
        lg._write(data[k:k + 97])
    lg._close_file()
    files = lg.watch.status.files
    assert len(files) >= 10
    assert sum(_records_in(f) for f in files) == 160          # every record, each file whole records
    assert b"".join(Path(f).read_bytes() for f in files) == stream
    assert all(Path(f).stat().st_size < 1000 + 300 for f in files)


def test_not_pos_data_is_still_written(tmp_path):
    lg = PcsLogger("10.0.0.1", tmp_path, log=lambda m: None)
    lg._new_session()
    lg._write(b"x" * 1000)                                    # held while looking for a record
    lg._flush_skipped()                                       # connection ended: kept, not lost
    lg._close_file()
    assert Path(lg.watch.status.files[0]).read_bytes() == b"x" * 1000


def test_mark_rows_lost_on_a_bad_drive_do_not_raise(tmp_path):
    rec = MarkRecorder()
    info = rec.start(tmp_path, "P1", 10, {})
    rec._active[0].writer = SimpleNamespace(writerow=lambda r: (_ for _ in ()).throw(OSError("gone")))
    row = {c: 1.0 for c in ("time1_s", "lat_deg", "lon_deg", "height_m", "roll_deg", "pitch_deg", "heading_deg",
                             "speed_mps", "align_status", "rms_n_m", "rms_e_m", "rms_d_m")}
    row["time_type"] = "UTC"
    rec.add_nav(row)
    [closed] = rec.close_all()
    assert closed["lost_rows"] == 1 and closed["rows"] == 0 and info["mark"] == 1


# ---------- POS time ----------
def test_pos_time_gives_orange_light():
    now = time.time()
    s = LiveStatus(source_ip="10.0.0.1", nav_time=now, align=0, time_type=0, gnss_status="OmniSTAR", nsv=20,
                   rms_neu=(0.1, 0.1, 0.1))
    assert record_status(s, 0.5, 60, now=now)[:2] == (Health.WARN, "POS clock is not GPS or UTC")
    s.time_type = 2
    assert record_status(s, 0.5, 60, now=now)[0] == Health.GOOD


# ---------- waiting recordings ----------
def _recording(root, name, age_s=3600):
    d = root / name
    d.mkdir(parents=True)
    f = d / "LV_1_202611151726.000"
    f.write_bytes(b"x")
    t = time.time() - age_s
    os.utime(f, (t, t))
    return d


def test_find_and_process_pending(tmp_path):
    ok = _recording(tmp_path, "Ext1/SurveyorPOS_20261115_172607")
    noaa = _recording(tmp_path, "Ext2/SurveyorPOS_20261129_101500")
    bad = _recording(tmp_path, "SurveyorPOS_20261115_125428")
    live = _recording(tmp_path, "SurveyorPOS_20261129_140000", age_s=10)
    _recording(tmp_path, "Posdata/250519")                     # not a recording made by this app
    assert pending.find_recordings(tmp_path) == [bad, ok, noaa, live]

    def run(files, out):
        out.mkdir(parents=True, exist_ok=True)
        err = {ok: "", noaa: "Could not download any base station data.", bad: "No GPS week found (Group 3)."}
        folder = Path(files[0]).parent
        return SimpleNamespace(sessions=[SimpleNamespace(error=err[folder])], report_html=out / "PPK_Report.html",
                               marks=[1, 2])

    results = {r.folder: r for r in pending.process_pending(None, tmp_path, log=lambda m: None, run=run)}
    assert results[ok].state == pending.DONE and "2 image CSV" in results[ok].message
    assert results[noaa].state == pending.WAITING
    assert results[bad].state == pending.FAILED
    assert results[live].state == pending.SKIPPED and "still being recorded" in results[live].message
    again = {r.folder: r.state for r in pending.process_pending(None, tmp_path, log=lambda m: None, run=run)}
    assert again[ok] == again[bad] == pending.SKIPPED and again[noaa] == pending.WAITING   # only waiting retried
    assert pending.read_status(ok)["state"] == pending.DONE


# ---------- known points ----------
def test_known_points(tmp_path):
    f = tmp_path / "gcp.csv"
    f.write_text("name,lat_deg,lon_deg,height_m,note\nGCP1,37.6055,-77.4918,28.0,x\nFAR,37.7,-77.4,10,y\n")
    pts = knownpts.load(f)
    mark = SimpleNamespace(label="Position1", quality="fixed",
                           mean_llh=(37.6055 + 0.5 / 111194.9, -77.4918, 28.1))
    far = SimpleNamespace(label="Position2", quality="float", mean_llh=(37.65, -77.45, 0.0))
    [k] = knownpts.compare([mark, far], pts)
    assert k["point"] == "GCP1" and abs(k["north"] - 0.5) < 0.01 and abs(k["up"] - 0.1) < 1e-6


def test_known_points_bad_file(tmp_path):
    f = tmp_path / "gcp.csv"
    f.write_text("id,northing,easting\n1,2,3\n")
    try:
        knownpts.load(f)
    except knownpts.KnownPointsError as exc:
        assert "needs columns" in str(exc)
    else:
        raise AssertionError("expected an error")
