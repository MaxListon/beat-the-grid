"""The live contest. Run once a day at ~12:00 UTC (GitHub Actions):

  1. score every past forecast whose target day is now fully reported by EIA
  2. issue tomorrow's forecast for every region with the FROZEN model, and write it to
     forecasts/YYYY-MM-DD.csv (never overwritten -> the git history is the proof of timing)
  3. rebuild the website data

v1.1 (same model, day-2 weather) runs as a second step, `python -m grid.live v11`, after v1's
forecast is committed, so a slow weather server can delay or skip v1.1 but never v1.

The model in models/frozen/ was trained once, before launch, and is never retuned on live data.
"""
import datetime as dt
import json
import time

import pandas as pd

from . import eia as eia_mod
from . import model, weather
from .config import FORECASTS, ISSUE_HOUR_UTC, MODELS, WEATHER_LEAD, live_files, missed
from .features import WEATHER, build_region
from .regions import REGIONS, unique_points

FROZEN = MODELS / "frozen"
# v1.1: the same frozen model, fed the day-2 weather forecasts it was trained on (v1 reads the latest
# forecast, which the model never saw in training; see grid/audit.py). Its own log, scored separately;
# v1 is never changed. It is switched on by the folder existing.
V11 = FORECASTS / "v1.1"
V11_WEATHER_BUDGET_S = 900        # its own workflow step runs after v1 is committed; the step has a hard timeout too
EIA_SNAPSHOT = eia_mod.CACHE / "live_eia.parquet"    # v1's demand inputs, reused by the v1.1 step
# v1.1's day-2 weather, one file per point and target day. The workflow keeps this folder between runs
# (actions/cache), so a run that times out part-way keeps what it fetched and the next run finishes it.
DAY2_CACHE = weather.CACHE / "day2"
DAY2_BATCH = 20    # points per request: 78 points -> 4 requests instead of 78


def issue_opens(target: dt.date) -> pd.Timestamp:
    """Forecasts for `target` may be issued from 12:00 UTC the day before (see issue())."""
    return pd.Timestamp(target, tz="UTC") - pd.Timedelta(days=1) + pd.Timedelta(hours=ISSUE_HOUR_UTC)


def issue_closes(target: dt.date) -> pd.Timestamp:
    """Last moment `target` may be issued: 1 hour before its first forecast hour ends, i.e. local midnight
    in the earliest US time zone (05:00 UTC in winter, 04:00 in summer). issue() enforces the same rule."""
    return min(pd.Timestamp(target).tz_localize(r["tz"]).tz_convert("UTC") for r in REGIONS.values())


def v11_target(now: pd.Timestamp, folder=None) -> dt.date:
    """Which day v1.1 should issue for. Normally tomorrow (UTC). Between 00:00 UTC and today's deadline,
    if today's v1.1 forecast is still missing (late scheduler, slow weather server), today instead.

    This catch-up is fair for v1.1 only: its weather is the two-day-ahead forecast, whose values for
    `today` were all published by 12:00 UTC yesterday, and its demand stops at 06:00 UTC yesterday, so
    issuing later gives it no newer information. v1 reads the latest weather forecast, which keeps
    improving, so v1 keeps the strict window (12:00 to 24:00 UTC the day before)."""
    folder = folder or V11
    today = now.date()
    if not (folder / f"{today.isoformat()}.csv").exists() and now < issue_closes(today):
        return today
    return (now + pd.Timedelta(days=1)).date()


def v11_closed(now: pd.Timestamp) -> dt.date:
    """The last day whose v1.1 deadline has passed (v1.1 may catch up until issue_closes on the day)."""
    return now.date() if now >= issue_closes(now.date()) else now.date() - dt.timedelta(days=1)


def unexplained_misses(now: pd.Timestamp | None = None) -> list:
    """(model, day) for every day whose window has closed with no forecast and no note in that model's
    missed.json. The workflow opens one GitHub issue per entry, so a missed day is never silent;
    adding a note to missed.json (shown on the site) is how a miss is acknowledged."""
    now = now or pd.Timestamp.now(tz="UTC")
    out = []
    for name, folder, closed in (("v1", FORECASTS, now.date()), ("v1.1", V11, v11_closed(now))):
        if not folder.exists():
            continue
        f = folder / "missed.json"
        notes = json.loads(f.read_text()) if f.exists() else {}
        out += [(name, d) for d in missed(folder, today=closed) if d not in notes]
    return out


def due(target: dt.date, folder=None, now: pd.Timestamp | None = None) -> bool:
    """True when `target` still needs a forecast and its window is open, so a run only downloads
    weather when it can use it (runs every 3 hours would otherwise hammer the weather servers)."""
    now = now or pd.Timestamp.now(tz="UTC")
    return not ((folder or FORECASTS) / f"{target.isoformat()}.csv").exists() and now >= issue_opens(target)


def recent_eia(days: int = 400, today: dt.date | None = None) -> pd.DataFrame:
    """Demand history for the live forecast, the same inputs the backtest had at each cutoff.

    Over a year of history (the model compares last week with the past year), from the six-month
    bulk files, which lag by a day or more. The newest hours come from EIA's live Grid Monitor feed,
    used only where the bulk files have no value yet.

    EIA publishes each new half-year's bulk file some time after the half begins (on 2027-01-01 it
    wasn't there yet). Until then the live feed covers the whole new half. That is only accepted in
    the half's first 31 days; later, a missing file is an error.
    """
    today = today or dt.date.today()
    start = today - dt.timedelta(days=days)
    halves, y, h = [], start.year, "Jan_Jun" if start.month < 7 else "Jul_Dec"
    while (y, h) <= (today.year, "Jan_Jun" if today.month < 7 else "Jul_Dec"):
        halves.append((y, h))
        y, h = (y, "Jul_Dec") if h == "Jan_Jun" else (y + 1, "Jan_Jun")
    frames, rt_start = [], today - dt.timedelta(days=4)
    for y, h in halves:
        begins = dt.date(y, 1 if h == "Jan_Jun" else 7, 1)
        try:
            frames.append(eia_mod.parse(eia_mod.download(y, h)))
        except eia_mod.NotPublished as e:
            if (today - begins).days > 31:
                raise
            print(f"{e}; using the live feed from {begins}")
            rt_start = min(rt_start, begins - dt.timedelta(days=1))
    df = pd.concat(frames).drop_duplicates(["ba", "ts"], keep="last")
    df = df[df.ts >= pd.Timestamp(start, tz="UTC")]
    rt = eia_mod.realtime(list(REGIONS), rt_start, today + dt.timedelta(days=1))
    df = df.merge(rt, on=["ba", "ts"], how="outer")
    df["from_rt"] = df.demand.isna() & df.demand_rt.notna()      # scored only once the bulk file has it
    df["demand"] = df.demand.fillna(df.demand_rt.astype(df.demand.dtype))
    df["official_fc"] = df.official_fc.fillna(df.official_fc_rt.astype(df.official_fc.dtype))
    return df.drop(columns=["demand_rt", "official_fc_rt"]).sort_values(["ba", "ts"], ignore_index=True)


def live_weather() -> pd.DataFrame:
    pts = [weather.live_point(n, la, lo) for n, (la, lo) in unique_points().items()]
    return weather.weight_regions(pd.concat(pts, ignore_index=True))


def _covers(p: pd.DataFrame, target: dt.date) -> bool:
    """A cached point is reusable only if every variable is filled for the whole target day in every US
    time zone (00:00 UTC that day to 09:00 UTC the next). Hours published later are fetched again."""
    lo = pd.Timestamp(target, tz="UTC")
    w = p[(p.ts > lo) & (p.ts <= lo + pd.Timedelta(hours=33))]
    return len(w) == 33 and not w[list(weather.VARS.values())].isna().any().any()


def day2_weather(target: dt.date, budget_s: float = V11_WEATHER_BUDGET_S) -> pd.DataFrame:
    """v1.1's weather: the same day-2 forecasts the model was trained and backtested on.

    Hard time budget, including retries inside each request, so v1.1 can never push the job past its
    timeout and cost v1 its commit. Out of time -> TimeoutError -> v1.1 skips this run. Each point is
    saved as soon as its request returns, so the next run (every 3 hours) resumes instead of starting over."""
    t0 = time.monotonic()
    DAY2_CACHE.mkdir(parents=True, exist_ok=True)
    for old in DAY2_CACHE.glob("*.parquet"):          # keep only recent target days
        if old.name[:10] < (target - dt.timedelta(days=3)).isoformat():
            old.unlink()
    every = unique_points()
    path = {n: DAY2_CACHE / f"{target.isoformat()}__{n.replace(' ', '_')}.parquet" for n in every}
    pts, todo = {}, []
    for n in every:
        if path[n].exists():
            p = pd.read_parquet(path[n])
            if _covers(p, target):
                pts[n] = p
                continue
        todo.append(n)
    for i in range(0, len(todo), DAY2_BATCH):
        if i:
            time.sleep(weather.PAUSE_S)
        batch = todo[i:i + DAY2_BATCH]
        for n, p in zip(batch, weather.recent_day2_points({n: every[n] for n in batch}, deadline=t0 + budget_s), strict=True):
            p.to_parquet(path[n], index=False)
            pts[n] = p
    print(f"v1.1 day-2 weather: {len(pts)} points ({len(todo)} downloaded in {-(-len(todo) // DAY2_BATCH)} "
          f"requests, {len(pts) - len(todo)} kept from earlier runs) in {time.monotonic() - t0:.0f}s")
    return weather.weight_regions(pd.concat([pts[n] for n in every], ignore_index=True))


def issue(target: dt.date, eia: pd.DataFrame, wx: pd.DataFrame, now: pd.Timestamp | None = None,
          models_dir=None, folder=None, explain_why: bool = True, require_weather: bool = False,
          weather_lead: str | None = None) -> pd.DataFrame:
    """Issue one model's forecast for `target`. Defaults are model v1 (frozen/, forecasts/).

    `weather_lead`: the kind of weather forecast the model was trained on. When given, the weather
    passed in must be the same kind (weather.weight_regions records it), or nothing is issued.
    v1 passes none on purpose: it is the unchanged control that reads the latest forecast."""
    now = now or pd.Timestamp.now(tz="UTC")
    folder = folder or FORECASTS
    path = folder / f"{target.isoformat()}.csv"
    if path.exists():
        print(f"{path.name} already issued; not overwriting")
        return pd.read_csv(path)
    # Never issue early: before 12:00 UTC on the day before, the newest demand the backtest allowed
    # (up to 06:00 UTC) may not be published yet, so some inputs would be blank. A run at another
    # hour (manual, or a schedule that fires early) just scores and refreshes the site.
    opens = issue_opens(target)
    if now < opens:
        print(f"Not issuing {path.name} yet: forecasts for {target} are issued from {opens:%Y-%m-%d %H:%M} UTC")
        return None
    got = wx.attrs.get("weather_lead")
    if weather_lead and got != weather_lead:     # training-serving mismatch: refuse rather than publish
        raise ValueError(f"Weather mismatch: the model was trained on '{weather_lead}' weather forecasts "
                         f"but was given '{got}'. Nothing issued for {target}.")
    models = model.load(models_dir or FROZEN)
    rows, why = [], {}
    for ba in REGIONS:
        f = build_region(ba, eia[eia.ba == ba], wx[wx.ba == ba], target_days=pd.DatetimeIndex([pd.Timestamp(target)]))
        f = f[f.level168.notna()]
        if require_weather and f[WEATHER].isna().any().any():   # never guess: skip the region today
            print(f"{ba}: weather incomplete for {target}; not issued in {folder.name}")
            continue
        if f.empty:
            continue
        p = model.predict(models, f)
        rows.append(pd.DataFrame({"ba": ba, "ts_utc": f.ts.dt.strftime("%Y-%m-%dT%H:%MZ").values,
                                  "local_hour": f.hour.values, **{c: p[c].round(0).values for c in p}}))
        if explain_why:
            why[ba] = explain(models, f, p)
    if not rows:
        print(f"no region could be issued for {target} in {folder.name}")
        return None
    out = pd.concat(rows, ignore_index=True)
    first_hour = pd.to_datetime(out.ts_utc).min()
    if now >= first_hour - pd.Timedelta(hours=1):
        raise RuntimeError(f"Too late to issue a fair forecast for {target}: now={now}, first hour ends {first_hour}")
    out.insert(0, "issued_at_utc", now.strftime("%Y-%m-%dT%H:%MZ"))
    folder.mkdir(parents=True, exist_ok=True)
    out.to_csv(path, index=False)
    if explain_why:
        path.with_suffix(".why.json").write_text(json.dumps({"target": target.isoformat(), "regions": _no_nan(why)}, indent=1))
    print(f"issued {path.name}: {out.ba.nunique()} regions")
    return out


def _no_nan(o):
    """JSON has no NaN; write missing numbers as null so browsers can parse the file."""
    if isinstance(o, dict):
        return {k: _no_nan(v) for k, v in o.items()}
    if isinstance(o, float) and o != o:
        return None
    return o


DRIVERS = {
    "Weather": ["temp", "dewpoint", "cloud", "wind", "solar", "temp_3h", "temp_day_mean", "temp_day_max",
                "temp_day_min", "hdd", "cdd", "temp_minus_lag7d", "temp_minus_last", "solar_day_sum"],
    "Day of week & holidays": ["dow", "is_weekend", "is_holiday", "near_holiday"],
    "Recent demand trend": ["r_lag2d", "r_lag3d", "r_lag7d", "r_last", "r_level24"],
    "Season": ["month", "doy_sin", "doy_cos", "level_vs_year"],
}


def explain(models: dict, f: pd.DataFrame, p: pd.DataFrame) -> dict:
    """Why tomorrow looks the way it does, from the point model's own SHAP contributions.

    The model predicts demand / (last week's mean), so each contribution is a share of last week's
    average demand. Averaged over the day, they say how much each kind of input pushed tomorrow's
    average up or down. 'hour' and 'ba_code' only shape the daily profile, so they're left out.
    """
    from .features import FEATURES
    contrib = pd.DataFrame(models[0.5].predict(f[FEATURES], pred_contrib=True)[:, :-1], columns=FEATURES)
    drivers = {k: float(contrib[cols].sum(axis=1).mean()) for k, cols in DRIVERS.items()}
    last_week = float(f.level168.iloc[0])
    return {
        "avg_mw": float(p.p50.mean()), "peak_mw": float(p.p50.max()),
        "peak_hour": int(f.hour.iloc[int(p.p50.to_numpy().argmax())]),
        "last_week_avg_mw": last_week, "vs_last_week": float(p.p50.mean() / last_week - 1),
        "max_temp_c": float(f.temp.max()), "temp_vs_last_week_c": float(f.temp_minus_lag7d.mean()),
        "drivers": dict(sorted(drivers.items(), key=lambda kv: -abs(kv[1]))),
    }


def score(eia: pd.DataFrame, folder=None) -> pd.DataFrame:
    """Daily live score per region for every forecast file whose day is fully reported.

    Only hours with a value the operator actually reported count. When a report is missing, EIA's
    adjusted demand fills the gap with the operator's own day-ahead forecast, which would score the
    official forecast as perfect (NYIS and SCEG on 2026-11-17). Such a day waits until it's reported.
    """
    eia = eia[~eia.get("from_rt", False)] if "from_rt" in eia else eia
    if "demand_raw" in eia:
        eia = eia[eia.demand_raw.notna()]
    actual = eia.assign(ts_utc=eia.ts.dt.strftime("%Y-%m-%dT%H:%MZ"))[["ba", "ts_utc", "demand", "official_fc"]]
    folder = folder or FORECASTS
    out = []
    for f in live_files(folder):
        fc = pd.read_csv(f).merge(actual, on=["ba", "ts_utc"], how="left")
        for ba, g in fc.groupby("ba"):
            ok = g[(g.demand > 0) & (g.official_fc > 0)]
            if len(ok) < 23:          # day not fully reported yet
                continue
            out.append({"date": f.stem, "ba": ba, "hours": len(ok),
                        "mape_ours": float(((ok.p50 - ok.demand).abs() / ok.demand).mean()),
                        "mape_official": float(((ok.official_fc - ok.demand).abs() / ok.demand).mean()),
                        "in_80": float(((ok.demand >= ok.p10) & (ok.demand <= ok.p90)).mean())})
    s = pd.DataFrame(out, columns=["date", "ba", "hours", "mape_ours", "mape_official", "in_80"])
    s.to_csv(folder / "live_scores.csv", index=False)
    return s


def main() -> None:
    """v1: score, issue tomorrow, rebuild the site. Never touches v1.1's weather feed."""
    from . import site_data
    eia = recent_eia()
    eia.to_parquet(EIA_SNAPSHOT)            # the v1.1 step uses the same demand inputs
    scores = score(eia)
    now = pd.Timestamp.now(tz="UTC")
    target = (now + pd.Timedelta(days=1)).date()
    if due(target, now=now):               # weather is only needed when there is a forecast to issue
        issue(target, eia, live_weather(), now=now)
    else:
        issue(target, eia, pd.DataFrame(), now=now)   # prints why nothing is issued; never reads the weather
    scores11 = score(eia, V11) if V11.exists() else None
    site_data.build_live(eia, scores, scores11)
    try:                                   # the share image shows the latest live forecast; never let it block a forecast
        from . import og_image
        og_image.build()
    except Exception as e:  # noqa: BLE001
        print(f"share image not updated: {e}")


def main_v11() -> None:
    """v1.1: issue tomorrow (or catch up on today, see v11_target) with day-2 weather, then refresh the
    site. Run after v1 is committed.

    Skips without downloading anything when v1.1 is off, tomorrow's v1.1 forecast already exists, or its
    issue window hasn't opened. Any failure is printed, never raised: v1.1 must not fail the daily job.
    """
    from . import site_data
    now = pd.Timestamp.now(tz="UTC")
    target = v11_target(now)
    if not V11.exists():
        print("v1.1 is off")
        return
    if (V11 / f"{target.isoformat()}.csv").exists():
        print(f"v1.1 {target}.csv already issued")
        return
    if not due(target, V11, now=now):
        print(f"v1.1: not issuing {target}.csv yet: the window opens {issue_opens(target):%Y-%m-%d %H:%M} UTC")
        return
    try:
        fresh = EIA_SNAPSHOT.exists() and dt.date.fromtimestamp(EIA_SNAPSHOT.stat().st_mtime) == dt.date.today()
        eia = pd.read_parquet(EIA_SNAPSHOT) if fresh else recent_eia()
        issue(target, eia, day2_weather(target), folder=V11, explain_why=False, require_weather=True,
              weather_lead=WEATHER_LEAD)     # still refuses if the weather download ran past the deadline
        site_data.build_live(eia, pd.read_csv(FORECASTS / "live_scores.csv"), score(eia, V11))
    except Exception as e:  # noqa: BLE001
        print(f"v1.1 forecast not issued: {e}")


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["v11"]:
        main_v11()
    elif sys.argv[1:] == ["misses"]:            # one "model day" line per unexplained missed forecast
        for m, d in unexplained_misses():
            print(m, d)
    else:
        main()
