"""Live audit: why v1's live error ran above its backtest, measured by replaying the live days.

The frozen v1 model is re-run on every live day with the inputs it had in the backtest: day-2 weather
forecasts (Open-Meteo previous runs, all published before the 12:00 UTC issue time) and EIA's demand
history. Compared with the forecasts actually published, that isolates the effect of the live job's
weather feed, which is Open-Meteo's latest forecast rather than the day-2 forecast the model learned on.

The replay is a diagnosis, never a live result: its numbers are labelled as a replay on the site and
are not added to the live record. The fix (v1.1, grid/live.py) only counts from the day it went live.

    python -m grid.audit        -> docs/data/audit.json
"""
import datetime as dt
import json

import numpy as np
import pandas as pd

from . import eia as eia_mod
from . import model, weather
from .config import FORECASTS, SITE_DATA, live_files
from .features import build_region
from .live import FROZEN
from .regions import REGIONS, unique_points


def _fair() -> pd.Series:
    lb = pd.DataFrame(json.loads((SITE_DATA / "leaderboard.json").read_text()))
    return lb[~lb.suspect_official].set_index("ba").mean_mw


def run(through: dt.date | None = None) -> dict:
    files = [f for f in live_files(FORECASTS) if through is None or f.stem <= through.isoformat()]
    days = pd.DatetimeIndex([pd.Timestamp(f.stem) for f in files])
    first = days.min().date()
    end = dt.date.today() + dt.timedelta(days=1)
    pts = [weather.archive_point(n, la, lo, end) for n, (la, lo) in unique_points().items()]
    pts = [p[p.ts >= pd.Timestamp(first - dt.timedelta(days=30), tz="UTC")] for p in pts]
    wx = weather.weight_regions(pd.concat(pts, ignore_index=True))
    start = first - dt.timedelta(days=400)
    halves = sorted({(d.year, "Jan_Jun" if d.month < 7 else "Jul_Dec") for d in pd.date_range(start, end, freq="MS")})
    e = pd.concat([eia_mod.parse(eia_mod.download(y, h)) for y, h in halves]).drop_duplicates(["ba", "ts"], keep="last")
    e = e[e.ts >= pd.Timestamp(start, tz="UTC")]
    frozen = model.load(FROZEN)

    rows, temps = [], []
    for ba in REGIONS:
        f = build_region(ba, e[e.ba == ba], wx[wx.ba == ba], target_days=days)
        f = f[f.level168.notna()]
        if f.empty:
            continue
        rows.append(pd.DataFrame({"ba": ba, "ts_utc": f.ts.dt.strftime("%Y-%m-%dT%H:%MZ").values,
                                  "replay": model.predict(frozen, f).p50.values}))
        temps.append(f.groupby(f.local_date.dt.strftime("%Y-%m-%d")).temp_day_max.first().rename("day2_max").reset_index()
                     .assign(ba=ba).rename(columns={"local_date": "date"}))
    replay = pd.concat(rows, ignore_index=True)
    actual = e.assign(ts_utc=e.ts.dt.strftime("%Y-%m-%dT%H:%MZ"))
    actual = actual[actual.demand_raw.notna() & (actual.demand > 0) & (actual.official_fc > 0)]   # reported hours only

    fair, out, gaps = _fair(), [], []
    for f in files:
        d = (pd.read_csv(f).merge(replay, on=["ba", "ts_utc"]).merge(actual[["ba", "ts_utc", "demand", "official_fc"]], on=["ba", "ts_utc"]))
        d = d[d.ba.isin(fair.index)]
        if d.ba.nunique() < 0.8 * len(fair):
            continue                                  # day not reported yet
        for k, c in (("live", "p50"), ("replay", "replay"), ("official", "official_fc")):
            d[f"e_{k}"] = (d[c] - d.demand) / d.demand
        d = d[(d[["e_live", "e_replay", "e_official"]].abs() <= 0.5).all(axis=1)]           # same glitch rule as scoring
        g = d.groupby("ba")[["e_live", "e_replay", "e_official"]]
        mape, bias = g.apply(lambda x: x.abs().mean()), g.mean()
        w = fair.reindex(mape.index) / fair.reindex(mape.index).sum()
        out.append({"date": f.stem, **{f"mape_{k}": float((mape[f"e_{k}"] * w).sum()) for k in ("live", "replay", "official")},
                    **{f"bias_{k}": float((bias[f"e_{k}"] * w).sum()) for k in ("live", "replay", "official")}})
        why = f.with_suffix(".why.json")
        if why.exists():                              # the live feed's max temperature, as recorded on the day
            r = json.loads(why.read_text().replace("NaN", "null"))["regions"]
            gaps += [{"date": f.stem, "ba": b, "live_max": v.get("max_temp_c")} for b, v in r.items() if v.get("max_temp_c") is not None]
    t = pd.DataFrame(gaps).merge(pd.concat(temps), on=["date", "ba"])
    t = t[t.ba.isin(fair.index)]
    tw = t.ba.map(fair)
    res = pd.DataFrame(out)
    audit = {
        "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "days": out,
        "summary": {"days": len(out), "first": res.date.min(), "last": res.date.max(),
                    **{c: float(res[c].mean()) for c in res.columns if c != "date"}},
        "temp_gap_c": float(np.average(t.live_max - t.day2_max, weights=tw)),
    }
    (SITE_DATA / "audit.json").write_text(json.dumps(audit, indent=1))
    return audit


if __name__ == "__main__":
    a = run()
    s = a["summary"]
    print(f"{s['days']} live days {s['first']}..{s['last']}")
    for k in ("live", "replay", "official"):
        print(f"  {k:8s} error {s['mape_' + k] * 100:.2f}%  bias {s['bias_' + k] * 100:+.2f}%")
    print(f"  live feed max temperature minus day-2 forecast: {a['temp_gap_c']:+.2f} C")
