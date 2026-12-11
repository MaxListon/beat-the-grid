"""Training-serving parity for weather, the bug the live audit found in Dec 2026.

v1 was trained and backtested on day-2 weather forecasts but fed the latest forecast live, which
shifted its live forecasts upward. These tests pin the fix: v1.1's live weather is the backtest's
weather, every weather table says which kind it is, and issue() refuses a mismatched input.
All offline: the weather API is replaced by a fake that gives day-2 and latest forecasts different values.
"""
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from grid import live, weather
from grid.config import WEATHER_LEAD

from .test_fairness import synthetic
from .test_live import isolated  # noqa: F401  (fixture)

TODAY = dt.date(2026, 12, 9)


def fake_get(url, params, tries=6, deadline=None):
    """Hourly values from the time and latitude; the 'latest' forecast runs 2 units off the day-2 one.
    Several comma-separated locations get a list back, one entry per location, like the real API."""
    if "start_date" in params:
        start, end = dt.date.fromisoformat(params["start_date"]), dt.date.fromisoformat(params["end_date"])
    else:
        start = TODAY - dt.timedelta(days=params["past_days"])
        end = TODAY + dt.timedelta(days=params["forecast_days"] - 1)
    t = pd.date_range(f"{start} 00:00", f"{end} 23:00", freq="h")
    base = (t.day_of_year * 24 + t.hour).to_numpy(dtype=float) % 37
    out = []
    for lat in str(params["latitude"]).split(","):
        hourly = {"time": [x.strftime("%Y-%m-%dT%H:%M") for x in t]}
        for name in params["hourly"].split(","):
            hourly[name] = (base + float(lat) + (0.0 if name.endswith(WEATHER_LEAD) else 2.0)).tolist()
        out.append({"hourly": hourly})
    return out if len(out) > 1 else out[0]


@pytest.fixture
def offline(tmp_path, monkeypatch):
    monkeypatch.setattr(weather, "_get", fake_get)
    monkeypatch.setattr(weather, "CACHE", tmp_path)
    monkeypatch.setattr(weather, "PAUSE_S", 0)
    return tmp_path


def _overlap(a, b):
    cols = list(weather.VARS.values())
    m = a.merge(b, on="ts", suffixes=("_a", "_b"))
    assert len(m) > 24 * 7
    return m[[c + "_a" for c in cols]].to_numpy(), m[[c + "_b" for c in cols]].to_numpy()


def test_v11_live_weather_is_the_backtests_weather(offline):
    backtest = weather.archive_point("p", 40.0, -75.0, end=TODAY + dt.timedelta(days=2))
    v11 = weather.recent_day2_point("p", 40.0, -75.0, today=TODAY)
    a, b = _overlap(backtest, v11)
    np.testing.assert_array_equal(a, b)                 # same numbers, hour for hour
    assert (backtest["lead"] == WEATHER_LEAD).all() and (v11["lead"] == WEATHER_LEAD).all()


def test_the_check_would_have_caught_v1s_feed(offline):
    """v1's live feed differs from the backtest's weather, so the comparison above is not vacuous."""
    backtest = weather.archive_point("p", 40.0, -75.0, end=TODAY + dt.timedelta(days=2))
    v1 = weather.live_point("p", 40.0, -75.0)
    a, b = _overlap(backtest, v1)
    assert not np.array_equal(a, b)
    assert (v1["lead"] == "latest").all()


def test_region_weather_records_its_lead(offline):
    name, (la, lo) = next(iter(weather.unique_points().items()))
    day2 = weather.weight_regions(weather.recent_day2_point(name, la, lo, today=TODAY))
    latest = weather.weight_regions(weather.live_point(name, la, lo))
    assert day2.attrs["weather_lead"] == WEATHER_LEAD
    assert latest.attrs["weather_lead"] == "latest"
    mixed = pd.concat([weather.recent_day2_point(name, la, lo, today=TODAY), weather.live_point(name, la, lo)])
    assert weather.weight_regions(mixed).attrs["weather_lead"] == "mixed"


def test_issue_refuses_weather_the_model_was_not_trained_on(isolated):  # noqa: F811
    eia, wx = synthetic("CISO", days=60)
    target, now = pd.Timestamp("2025-02-20").date(), pd.Timestamp("2025-02-19 12:05", tz="UTC")
    wx.attrs["weather_lead"] = "latest"
    with pytest.raises(ValueError, match="Weather mismatch"):
        live.issue(target, eia, wx, now=now, weather_lead=WEATHER_LEAD)
    assert not (isolated / f"{target}.csv").exists()     # nothing published
    wx.attrs["weather_lead"] = WEATHER_LEAD
    assert len(live.issue(target, eia, wx, now=now, weather_lead=WEATHER_LEAD)) == 24


def test_one_request_for_many_points_matches_one_request_each(offline):
    pts = dict(list(weather.unique_points().items())[:5])
    together = weather.recent_day2_points(pts, today=TODAY)
    for (n, (la, lo)), got in zip(pts.items(), together, strict=True):
        alone = weather.recent_day2_point(n, la, lo, today=TODAY)
        pd.testing.assert_frame_equal(got, alone)        # same values, and each frame on the right point
        assert got["point"].iloc[0] == n


def test_day2_weather_resumes_after_a_timeout(tmp_path, monkeypatch):
    target = TODAY + dt.timedelta(days=1)
    names = dict(list(weather.unique_points().items())[:3])
    calls, stall = [], [True]

    def fetch(points, deadline=None):                  # one point per request here (DAY2_BATCH = 1)
        (name,) = points
        calls.append(name)
        if len(calls) == 2 and stall:                  # the second download of the first run stalls, once
            stall.pop()
            raise TimeoutError("slow server")
        ts = pd.date_range(f"{TODAY - dt.timedelta(days=10)} 01:00", f"{TODAY + dt.timedelta(days=3)} 00:00",
                           freq="h", tz="UTC")
        df = pd.DataFrame({"ts": ts, **{c: np.float32(1.0) for c in weather.VARS.values()}})
        return [df.assign(point=name, lead=WEATHER_LEAD)]

    monkeypatch.setattr(live, "DAY2_CACHE", tmp_path)
    monkeypatch.setattr(live, "DAY2_BATCH", 1)
    monkeypatch.setattr(weather, "PAUSE_S", 0)
    monkeypatch.setattr(live, "unique_points", lambda: names)
    monkeypatch.setattr(weather, "recent_day2_points", fetch)
    with pytest.raises(TimeoutError):
        live.day2_weather(target)                      # first run: one point saved, then the server stalls
    assert len(list(tmp_path.glob("*.parquet"))) == 1
    calls.clear()
    wx = live.day2_weather(target)                     # next run downloads only the two that are missing
    assert len(calls) == 2 and wx.attrs["weather_lead"] == WEATHER_LEAD
    calls.clear()
    live.day2_weather(target)                          # and a later run needs no downloads at all
    assert calls == []
