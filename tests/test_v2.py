"""v1.1 runs beside v1 and can never touch v1's log; the v2 calendar inputs (not launched) stay correct."""
import pandas as pd
import pytest

from grid import live, model
from grid.features import FEATURES, FEATURES_V2, HOLIDAY_V2, _holiday_context, _holiday_dates, build_region

from .test_fairness import synthetic
from .test_live import FakeBooster, isolated  # noqa: F401  (fixture)


def _days(start, end):
    df = pd.DataFrame({"local_date": pd.date_range(start, end, freq="D")})
    df["dow"] = df.local_date.dt.day_of_week
    _holiday_context(df, _holiday_dates(range(2025, 2028)))
    return df.set_index(df.local_date.dt.strftime("%m-%d"))


def test_thanksgiving_weekend_and_the_week_after():
    d = _days("2026-11-20", "2026-12-03")
    assert d.loc["11-26", "days_to_holiday"] == 0 and d.loc["11-25", "days_to_holiday"] == 1
    assert d.loc[["11-27", "11-28", "11-29"], "holiday_weekend"].eq(1).all()          # Fri-Sun after Thanksgiving
    assert d.loc["11-30", "holiday_weekend"] == 0
    assert d.loc["11-30", "holidays_in_last_week"] == 2                                # the scaling week holds Thu + Fri
    assert d.loc["11-20", "holidays_in_last_week"] == 0


def test_year_end_week_and_last_week_lag():
    d = _days("2026-12-20", "2027-01-05")
    assert d.loc[["12-24", "12-28", "01-01"], "year_end"].eq(1).all()
    assert d.loc[["12-23", "01-02"], "year_end"].eq(0).all()
    assert d.loc["12-31", "lag7d_holiday"] == 1                                         # a week earlier was Christmas Eve


def test_v2_features_are_calendar_only_and_v1_list_unchanged():
    assert FEATURES_V2[:len(FEATURES)] == FEATURES and FEATURES_V2[len(FEATURES):] == HOLIDAY_V2
    eia, wx = synthetic("CISO", days=60)
    a = build_region("CISO", eia, wx, target_days=pd.DatetimeIndex([pd.Timestamp("2025-02-20")]))
    b = build_region("CISO", eia.assign(demand=eia.demand * 3), wx, target_days=pd.DatetimeIndex([pd.Timestamp("2025-02-20")]))
    pd.testing.assert_frame_equal(a[HOLIDAY_V2], b[HOLIDAY_V2])                          # no demand data in them


def test_v11_writes_only_to_its_own_folder_and_skips_missing_weather(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "FORECASTS", tmp_path)
    monkeypatch.setattr(live, "REGIONS", {"CISO": {"tz": "America/Los_Angeles"}})
    monkeypatch.setattr(model, "load", lambda _: {0.1: FakeBooster(0.9), 0.5: FakeBooster(1.0), 0.9: FakeBooster(1.1)})
    eia, wx = synthetic("CISO", days=60)
    out = live.issue(pd.Timestamp("2025-02-20").date(), eia, wx, now=pd.Timestamp("2025-02-19 12:05", tz="UTC"),
                     folder=tmp_path / "v1.1", explain_why=False, require_weather=True)
    assert len(out) == 24
    assert (tmp_path / "v1.1" / "2025-02-20.csv").exists()
    assert not (tmp_path / "2025-02-20.csv").exists() and not list(tmp_path.glob("v1.1/*.why.json"))
    gap = wx.assign(cloud=wx.cloud.where(wx.ts.dt.date != pd.Timestamp("2025-02-21").date()))   # a hole in tomorrow's weather
    assert live.issue(pd.Timestamp("2025-02-21").date(), eia, gap, now=pd.Timestamp("2025-02-20 12:05", tz="UTC"),
                      folder=tmp_path / "v1.1", explain_why=False, require_weather=True) is None
    assert not (tmp_path / "v1.1" / "2025-02-21.csv").exists()


def test_v11_weather_never_waits_past_its_deadline(monkeypatch):
    import time

    import pytest
    import requests

    from grid import weather

    class Throttled:
        status_code, text = 429, "rate limited"

    calls, slept = [], []
    monkeypatch.setattr(requests, "get", lambda *a, **k: calls.append(k["timeout"]) or Throttled())
    monkeypatch.setattr(time, "sleep", slept.append)
    with pytest.raises(TimeoutError):                       # throttled with 60 s left: no 120 s back-off
        weather._get("u", {}, deadline=time.monotonic() + 60)
    assert len(calls) == 1 and calls[0] <= 60 and not slept
    with pytest.raises(TimeoutError):                       # already out of time: no request at all
        weather._get("u", {}, deadline=time.monotonic() - 1)
    assert len(calls) == 1
    with pytest.raises(RuntimeError):                       # v1's path (no deadline) still backs off and retries
        weather._get("u", {}, tries=2)
    assert slept == [120, 240]


def test_v11_step_skips_without_downloading_and_never_raises(tmp_path, monkeypatch, capsys):
    def boom(*a, **k):
        raise AssertionError("should not download")

    monkeypatch.setattr(live, "V11", tmp_path / "v1.1")
    monkeypatch.setattr(live, "day2_weather", boom)
    monkeypatch.setattr(live, "recent_eia", boom)
    live.main_v11()                                                       # folder missing: v1.1 is off
    assert "v1.1 is off" in capsys.readouterr().out
    (tmp_path / "v1.1").mkdir()
    target = (pd.Timestamp.now(tz="UTC") + pd.Timedelta(days=1)).date()
    (tmp_path / "v1.1" / f"{target}.csv").write_text("already here")
    live.main_v11()                                                       # backup run: nothing to do, no download
    assert "already issued" in capsys.readouterr().out
    (tmp_path / "v1.1" / f"{target}.csv").unlink()
    monkeypatch.setattr(live, "due", lambda *a, **k: False)
    live.main_v11()                                                       # window not open yet: no download
    assert "not issuing" in capsys.readouterr().out
    monkeypatch.setattr(live, "due", lambda *a, **k: True)
    monkeypatch.setattr(live, "EIA_SNAPSHOT", tmp_path / "missing.parquet")
    live.main_v11()                                                       # a failure is reported, not raised
    assert "v1.1 forecast not issued" in capsys.readouterr().out


def test_v11_catches_up_after_midnight_until_the_deadline(tmp_path):
    t = lambda s: pd.Timestamp(s, tz="UTC")                                          # noqa: E731
    d10, d11, d12 = (pd.Timestamp(x).date() for x in ("2026-12-10", "2026-12-11", "2026-12-12"))
    assert live.issue_closes(d11) == t("2026-12-11 05:00")                             # Eastern midnight, winter
    assert live.issue_closes(pd.Timestamp("2026-07-11").date()) == t("2026-07-11 04:00")  # summer time
    assert live.v11_target(t("2026-12-10 23:14"), tmp_path) == d11                     # normal: tomorrow
    assert live.v11_target(t("2026-12-11 00:38"), tmp_path) == d11                     # missed by midnight: catch up
    assert live.v11_target(t("2026-12-11 04:59"), tmp_path) == d11
    assert live.v11_target(t("2026-12-11 05:00"), tmp_path) == d12                     # deadline passed: move on
    (tmp_path / f"{d11}.csv").write_text("issued")
    assert live.v11_target(t("2026-12-11 00:38"), tmp_path) == d12                     # already issued: move on
    assert live.due(d11, tmp_path, now=t("2026-12-11 00:38")) is False
    assert live.due(d10, tmp_path, now=t("2026-12-11 00:38")) is True                  # window is open; issue() still
    # applies the "too late" rule using the forecast's own first hour, which matches issue_closes


def test_issue_closes_matches_issues_own_too_late_rule(isolated):  # noqa: F811
    eia, wx = synthetic("CISO", days=60)                          # the fixture's one region (Pacific: 08:00 UTC)
    target = pd.Timestamp("2025-02-20").date()
    closes = live.issue_closes(target)
    with pytest.raises(RuntimeError, match="Too late"):
        live.issue(target, eia, wx, now=closes)
    assert len(live.issue(target, eia, wx, now=closes - pd.Timedelta(minutes=1))) == 24


def test_missed_forecasts_raise_an_alert_until_explained(tmp_path, monkeypatch):
    v1, v11 = tmp_path, tmp_path / "v1.1"
    v11.mkdir()
    monkeypatch.setattr(live, "FORECASTS", v1)
    monkeypatch.setattr(live, "V11", v11)
    for d in ("2026-12-09", "2026-12-11"):
        (v1 / f"{d}.csv").write_text("x")
    (v11 / "2026-12-09.csv").write_text("x")
    now = pd.Timestamp("2026-12-11 03:00", tz="UTC")      # v1.1 can still catch up on Dec 11 until 05:00
    assert live.unexplained_misses(now) == [("v1", "2026-12-10"), ("v1.1", "2026-12-10")]
    (v1 / "missed.json").write_text('{"2026-12-10": {"reason": "scheduler ran late"}}')
    assert live.unexplained_misses(now) == [("v1.1", "2026-12-10")]
    later = pd.Timestamp("2026-12-11 05:00", tz="UTC")     # deadline passed: Dec 11 counts as missed for v1.1
    assert live.unexplained_misses(later) == [("v1.1", "2026-12-10"), ("v1.1", "2026-12-11")]
