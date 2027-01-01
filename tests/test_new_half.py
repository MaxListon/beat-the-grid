"""Around January 1 and July 1, EIA's new six-month file isn't published yet; the daily job must still run."""
import datetime as dt
import subprocess

import pandas as pd
import pytest

from grid import eia, live

HEADER = "Balancing Authority,UTC Time at End of Hour,Demand Forecast (MW),Demand (MW),Demand (MW) (Adjusted)\n"


def _fake_curl(monkeypatch, tmp_path, missing):
    """EIA's server: data files for every half-year except `missing`, which gets a web page with status 200."""
    def run(cmd, **kw):
        out, url = cmd[cmd.index("-o") + 1], cmd[-1]
        page = missing in url
        with open(out, "w") as f:
            f.write("<!doctype html>\n<html></html>\n" if page else HEADER + 'PJM,12/31/2026 11:00:00 PM,"90,000","91,000","91,000"\n')
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(eia, "CACHE", tmp_path)
    monkeypatch.setattr(eia.subprocess, "run", run)


def _fake_feed(monkeypatch):
    asked = []

    def realtime(bas, start, end):
        asked.append(start)
        ts = pd.date_range(pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC"), freq="h")
        return pd.DataFrame({"ba": "PJM", "ts": ts, "demand_rt": 80000.0, "official_fc_rt": 81000.0})
    monkeypatch.setattr(eia, "realtime", realtime)
    return asked


def test_web_page_instead_of_a_data_file_is_not_kept(monkeypatch, tmp_path):
    _fake_curl(monkeypatch, tmp_path, "2027_Jan_Jun")
    with pytest.raises(eia.NotPublished):
        eia.download(2027, "Jan_Jun")
    assert list(tmp_path.iterdir()) == []
    assert len(eia.parse(eia.download(2026, "Jul_Dec"))) == 1


@pytest.mark.parametrize("today", [dt.date(2027, 1, 1), dt.date(2027, 1, 10)])
def test_new_half_runs_on_the_live_feed_without_a_gap(monkeypatch, tmp_path, today):
    _fake_curl(monkeypatch, tmp_path, "2027_Jan_Jun")
    asked = _fake_feed(monkeypatch)
    df = live.recent_eia(today=today)
    assert asked[0] <= dt.date(2026, 12, 31)                         # from before the year began
    new = df[df.ts >= pd.Timestamp("2027-01-01", tz="UTC")]
    assert len(new) == (today - dt.date(2027, 1, 1)).days * 24 + 25 and new.demand.notna().all()
    assert new.from_rt.all()                                         # so none of it is scored yet
    bulk = df[df.ts == pd.Timestamp("2026-12-31 23:00", tz="UTC")]
    assert bulk.demand.tolist() == [91000.0] and not bulk.from_rt.any()   # a published value always wins


@pytest.mark.parametrize("missing,today", [("2027_Jan_Jun", dt.date(2027, 3, 1)), ("2026_Jul_Dec", dt.date(2027, 2, 15))])
def test_a_file_missing_later_is_still_an_error(monkeypatch, tmp_path, missing, today):
    _fake_curl(monkeypatch, tmp_path, missing)
    _fake_feed(monkeypatch)
    with pytest.raises(eia.NotPublished):
        live.recent_eia(today=today)
