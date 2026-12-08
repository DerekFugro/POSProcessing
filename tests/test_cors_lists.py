"""NOAA day lists: a list saved before NOAA finished posting the day is downloaded again
(2026-12-08: a list cached on 12-07 kept the 12-07 recording "waiting" for good)."""
import datetime as dt
import os
import time

import requests

from posproc.cors import CorsClient

DAY = dt.date(2026, 12, 7)                 # day of year 341
LINE = "rinex/2026/341/{s}/{s}3410.26o.gz\n"


class _Resp:
    def __init__(self, text):
        self.status_code, self.content = 200, text.encode()

    def raise_for_status(self):
        pass


class _Session:
    def __init__(self, text):
        self.text, self.calls = text, 0

    def get(self, url, timeout):
        self.calls += 1
        if self.text is None:
            raise requests.ConnectionError("offline")
        return _Resp(self.text)


def _client(tmp_path, text):
    c = CorsClient("https://example.invalid", tmp_path, log=lambda m: None)
    c.session = _Session(text)
    return c


def _cached_list(tmp_path, text, saved):
    p = tmp_path / "lists" / "2026.341.files.list"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    os.utime(p, (saved, saved))
    return p


def test_early_list_is_downloaded_again(tmp_path):
    on_the_day = dt.datetime(2026, 12, 7, 21, 38, tzinfo=dt.timezone.utc).timestamp()
    _cached_list(tmp_path, "", on_the_day)                          # nothing posted yet then
    c = _client(tmp_path, LINE.format(s="loyo") + LINE.format(s="ls02"))
    assert c.sites_on_day(DAY) == {"loyo", "ls02"} and c.session.calls == 1


def test_recent_early_list_is_reused_for_an_hour(tmp_path):
    _cached_list(tmp_path, LINE.format(s="loyo"), time.time() - 60)
    c = _client(tmp_path, LINE.format(s="ls02"))
    assert c.sites_on_day(DAY) == {"loyo"} and c.session.calls == 0


def test_final_list_is_kept(tmp_path):
    later = dt.datetime(2026, 12, 12, tzinfo=dt.timezone.utc).timestamp()   # 3+ days after the day
    _cached_list(tmp_path, LINE.format(s="loyo"), later)
    c = _client(tmp_path, LINE.format(s="ls02"))
    assert c.sites_on_day(DAY) == {"loyo"} and c.session.calls == 0


def test_offline_uses_the_old_list(tmp_path):
    _cached_list(tmp_path, LINE.format(s="loyo"), 0)
    c = _client(tmp_path, None)
    assert c.sites_on_day(DAY) == {"loyo"}
