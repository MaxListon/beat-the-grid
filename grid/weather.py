"""Archived weather FORECASTS (not observations) for every weather point.

Backtest: Open-Meteo Previous Runs API, variables suffixed `_previous_day2`, i.e. the value
the model predicted >= 48 h before the target hour. Every number used was published before
our 12:00 UTC issue time, so the backtest cannot peek at the actual weather.

Live: v1.1 reads the same day-2 forecasts (recent_day2_point). v1 reads the Open-Meteo Forecast API
(the latest forecast at run time), which the model never trained on; it is kept unchanged as the control.

Every frame records which kind of forecast it holds (`lead`: "previous_day2" or "latest"), and
weight_regions() passes it on as `attrs["weather_lead"]`, so live.issue() can refuse a model input
that doesn't match what the model was trained on (the training-serving mismatch found in Dec 2026).

Output: data/processed/weather.parquet  (ba, ts [UTC end-of-hour], temp, dewpoint, cloud, wind, solar)
        population-weighted across each region's points.
"""
import datetime as dt
import time

import pandas as pd
import requests

from .config import CACHE, FIRST_YEAR, FULL_WEATHER_FROM, PROCESSED, WEATHER_LEAD
from .regions import REGIONS, region_points, unique_points

try:  # use the OS certificate store when available (python.org macOS builds lack one)
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

VARS = {"temperature_2m": "temp", "dew_point_2m": "dewpoint", "cloud_cover": "cloud",
        "wind_speed_10m": "wind", "shortwave_radiation": "solar"}
ARCHIVE_URL = "https://previous-runs-api.open-meteo.com/v1/forecast"
PAUSE_S = 1.5   # one request at a time + this pause keeps us under the free tier's hourly budget
LIVE_URL = "https://api.open-meteo.com/v1/forecast"


def _get(url: str, params: dict, tries: int = 6, deadline: float | None = None) -> dict:
    """GET with back-off on throttling. With `deadline` (a time.monotonic() value), never waits or
    blocks past it: raises TimeoutError instead, so an optional caller (v1.1) can't hold up the job."""
    last = None
    for i in range(tries):
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left <= 1:
            raise TimeoutError(f"Open-Meteo: out of time ({last})")
        try:
            r = requests.get(url, params=params, timeout=240 if left is None else min(240, left),
                             headers={"User-Agent": "beat-the-grid/1.0"})
        except requests.RequestException as e:   # timeouts while throttled: back off
            last = e
        else:
            if r.status_code != 429 and r.status_code < 500:
                r.raise_for_status()
                return r.json()
            last = f"{r.status_code} {r.text[:200]}"   # rate limit / server: wait and retry
        wait = min(120 * (i + 1), 600)
        if deadline is not None and time.monotonic() + wait > deadline:
            raise TimeoutError(f"Open-Meteo: no time left to retry ({last})")
        time.sleep(wait)
    raise RuntimeError(f"Open-Meteo failed after {tries} tries: {last}")


def _frame(js: dict, suffix: str = "") -> pd.DataFrame:
    h = js["hourly"]
    df = pd.DataFrame({"ts_start": pd.to_datetime(h["time"], utc=True)})
    for api, short in VARS.items():
        vals = h.get(api + suffix)
        df[short] = (pd.to_numeric(pd.Series(vals), errors="coerce").astype("float32")
                     if vals is not None else pd.Series(float("nan"), index=df.index, dtype="float32"))
    # Open-Meteo stamps hours by their start; EIA by their end -> shift to end-of-hour
    df["ts"] = df.pop("ts_start") + pd.Timedelta(hours=1)
    return df


def _quarters(end: dt.date):
    for y in range(FIRST_YEAR, end.year + 1):
        for q in range(4):
            start = dt.date(y, 3 * q + 1, 1)
            if start > end:
                return
            stop = (dt.date(y + (q == 3), (3 * q + 3) % 12 + 1, 1) - dt.timedelta(days=1))
            yield y, q + 1, start, min(stop, end)


def archive_point(name: str, lat: float, lon: float, end: dt.date) -> pd.DataFrame:
    """Day-2 forecasts for one point, fetched and cached per quarter (small, resumable requests).

    Completed quarters never change, so they are fetched once; only the current quarter refreshes.
    """
    out = []
    for y, q, start, stop in _quarters(end):
        path = CACHE / "weather" / f"{name.replace(' ', '_')}_{y}Q{q}.parquet"
        complete = stop < end
        if path.exists() and complete:
            out.append(pd.read_parquet(path))
            continue
        # Before 2024 only temperature was archived; asking for the rest just burns API quota
        wanted = VARS if y >= FULL_WEATHER_FROM else {"temperature_2m": "temp"}
        js = _get(ARCHIVE_URL, {"latitude": lat, "longitude": lon, "timezone": "UTC",
                                "start_date": start.isoformat(), "end_date": stop.isoformat(),
                                "hourly": ",".join(f"{v}_{WEATHER_LEAD}" for v in wanted)})
        df = _frame(js, suffix=f"_{WEATHER_LEAD}")
        path.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(path, index=False)
        out.append(df)
        time.sleep(PAUSE_S)  # be gentle: the free API throttles bursts of heavy archive queries
    df = pd.concat(out, ignore_index=True)
    df["point"] = name
    df["lead"] = WEATHER_LEAD
    return df


# Features compare the target day's temperature with the same hour a week earlier, so the live
# request must reach back further than 7 days before tomorrow (8+ days before today).
LIVE_PAST_DAYS = 10


def live_point(name: str, lat: float, lon: float) -> pd.DataFrame:
    js = _get(LIVE_URL, {"latitude": lat, "longitude": lon, "timezone": "UTC", "past_days": LIVE_PAST_DAYS,
                         "forecast_days": 3, "hourly": ",".join(VARS)})
    df = _frame(js)
    df["point"] = name
    df["lead"] = "latest"
    return df


def recent_day2_points(points: dict, today: dt.date | None = None, deadline: float | None = None) -> list:
    """Live inputs for v1.1, several points in one request: the same day-2 forecasts the backtest
    trained on, for the last LIVE_PAST_DAYS days through the day after tomorrow. Every value was
    published before the 12:00 UTC issue time (checked 2026-12-03: at 11:05 UTC the day-2 values
    already reach two days out). `points` maps name -> (lat, lon); returns one frame per point, in order.

    One request per point (78 in all) regularly ran out of time on the slow previous-runs server;
    a few multi-point requests return the same values in seconds.

    v1 reads Open-Meteo's latest forecast instead, which the model never saw in training; the live
    audit (grid/audit.py) shows that mismatch caused most of v1's live over-forecast.
    """
    today = today or dt.date.today()
    names = list(points)
    js = _get(ARCHIVE_URL, {"latitude": ",".join(str(points[n][0]) for n in names),
                            "longitude": ",".join(str(points[n][1]) for n in names), "timezone": "UTC",
                            "start_date": (today - dt.timedelta(days=LIVE_PAST_DAYS)).isoformat(),
                            "end_date": (today + dt.timedelta(days=2)).isoformat(),
                            "hourly": ",".join(f"{v}_{WEATHER_LEAD}" for v in VARS)}, deadline=deadline)
    js = js if isinstance(js, list) else [js]       # the API answers one point with an object, several with a list
    if len(js) != len(names):
        raise ValueError(f"Open-Meteo returned {len(js)} locations for {len(names)} requested")
    out = []
    for n, j in zip(names, js, strict=True):
        df = _frame(j, suffix=f"_{WEATHER_LEAD}")
        df["point"] = n
        df["lead"] = WEATHER_LEAD
        out.append(df)
    return out


def recent_day2_point(name: str, lat: float, lon: float, today: dt.date | None = None,
                      deadline: float | None = None) -> pd.DataFrame:
    """One point of recent_day2_points (same request, same values)."""
    return recent_day2_points({name: (lat, lon)}, today=today, deadline=deadline)[0]


def weight_regions(points: pd.DataFrame) -> pd.DataFrame:
    """Population-weighted average weather per region and hour."""
    rows = []
    for ba in REGIONS:
        w = pd.DataFrame([(n, wt) for n, _, _, wt in region_points(ba)], columns=["point", "w"])
        m = points.merge(w, on="point")
        cols = list(VARS.values())
        # Weighted mean per variable, using only the points that have a value. A missing value must
        # stay missing (NaN), never become 0: before Feb 2024 only temperature was archived.
        vals = m[cols]
        wts = vals.notna().mul(m.w, axis=0)
        agg = vals.mul(m.w, axis=0).groupby(m.ts).sum(min_count=1) / wts.groupby(m.ts).sum().replace(0, float("nan"))
        agg["ba"] = ba
        rows.append(agg.reset_index())
    out = pd.concat(rows, ignore_index=True)
    leads = set(points["lead"].dropna()) if "lead" in points else set()
    out.attrs["weather_lead"] = leads.pop() if len(leads) == 1 else ("mixed" if leads else None)
    return out


def build(end: dt.date | None = None) -> pd.DataFrame:
    end = end or dt.date.today() + dt.timedelta(days=1)
    pts = unique_points()
    frames = []
    for i, (name, (lat, lon)) in enumerate(pts.items(), 1):
        frames.append(archive_point(name, lat, lon, end))
        print(f"weather {i}/{len(pts)} {name}: {len(frames[-1]):,} hours", flush=True)
    w = weight_regions(pd.concat(frames, ignore_index=True))
    PROCESSED.mkdir(parents=True, exist_ok=True)
    w.to_parquet(PROCESSED / "weather.parquet", index=False)
    return w


if __name__ == "__main__":
    print(build().describe().round(1).to_string())
