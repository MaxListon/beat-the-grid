"""v1.1 runs beside v1 and can never touch v1's log; the v2 calendar inputs (not launched) stay correct."""
import pandas as pd

from grid import live, model
from grid.features import FEATURES, FEATURES_V2, HOLIDAY_V2, _holiday_context, _holiday_dates, build_region

from .test_fairness import synthetic
from .test_live import FakeBooster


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
