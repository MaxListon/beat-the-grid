"""Model v2 vs v1: the launch test, with its rules fixed before any v2 result was seen (2026-12-03).

Both versions run through the same walk-forward backtest (grid/backtest.py: retrain every quarter on the
past only), on the same hours, scored with the same glitch rule and the same headline regions as v1.

v2 launches only if ALL of these hold:
  1. Lower demand-weighted error than v1, and the difference is significant (Diebold-Mariano on daily
     demand-weighted error, p < 0.05).
  2. Lower demand-weighted error than v1 in the holiday windows (the weakness the live record found).
  3. No large region (average demand >= 10 GW) gets worse by more than 5% (relative).
  4. The 80% range still holds 78-82% of actual demand (checked on the final model with intervals).
If v2 fails, it doesn't launch and the result is published anyway.

    python -m grid.compare backtest_v1 backtest_v2
"""
import json
import sys

import numpy as np
import pandas as pd

from .config import PROCESSED, SITE_DATA
from .evaluate import GLITCH_APE
from .features import _holiday_dates
from .stats import diebold_mariano

BIG_REGION_MW = 10_000
MAX_REGRESSION = 0.05
COVERAGE = (0.78, 0.82)


def _fair() -> pd.Series:
    """Headline regions and their weights, exactly as published for v1 (docs/data/leaderboard.json)."""
    lb = pd.DataFrame(json.loads((SITE_DATA / "leaderboard.json").read_text()))
    return lb[~lb.suspect_official].set_index("ba").mean_mw


def holiday_window(dates: pd.Series) -> pd.Series:
    """Days a holiday disturbs: each holiday +-1 day, Thanksgiving Wed-Mon, and Dec 23 - Jan 2."""
    d = pd.to_datetime(dates)
    hd = _holiday_dates(range(d.dt.year.min() - 1, d.dt.year.max() + 2))
    near = {h + pd.Timedelta(days=k).to_pytimedelta() for h in hd for k in (-1, 0, 1)}
    md = d.dt.month * 100 + d.dt.day
    tg = d.map(lambda x: any(abs((x - pd.Timestamp(h)).days) <= 4 and pd.Timestamp(h).month == 11
                             and pd.Timestamp(h).day >= 22 for h in hd))
    return d.dt.date.isin(near) | (md >= 1223) | (md <= 102) | tg


def load(name: str, fair: pd.Series) -> pd.DataFrame:
    bt = pd.read_parquet(PROCESSED / f"{name}.parquet")
    bt = bt[bt.ba.isin(fair.index) & (bt.demand > 0) & (bt.official_fc > 0) & bt.p50.notna()]
    return bt[["ba", "ts", "local_date", "demand", "official_fc", "p10", "p50", "p90"]]


def compare(a_name: str, b_name: str) -> dict:
    fair = _fair()
    a, b = load(a_name, fair), load(b_name, fair)
    d = a.merge(b[["ba", "ts", "p10", "p50", "p90"]], on=["ba", "ts"], suffixes=("_a", "_b"))
    for k in ("a", "b"):
        d[f"ape_{k}"] = (d[f"p50_{k}"] - d.demand).abs() / d.demand
        d[f"in80_{k}"] = (d.demand >= d[f"p10_{k}"]) & (d.demand <= d[f"p90_{k}"])
    d["ape_off"] = (d.official_fc - d.demand).abs() / d.demand
    d = d[(d[["ape_a", "ape_b", "ape_off"]] <= GLITCH_APE).all(axis=1)]          # same glitch rule, all sides
    d["w"] = d.ba.map(fair)
    d["hol"] = holiday_window(d.local_date).values

    def weighted(sub):   # region means, then demand-weighted across regions (the headline method)
        r = sub.groupby("ba")[["ape_a", "ape_b", "ape_off", "in80_a", "in80_b"]].mean()
        w = fair.reindex(r.index) / fair.reindex(r.index).sum()
        return r.mul(w, axis=0).sum()

    allw, holw, normw = weighted(d), weighted(d[d.hol]), weighted(d[~d.hol])
    daily = d.groupby(["local_date", "ba"])[["ape_a", "ape_b"]].mean().reset_index()
    daily["w"] = daily.ba.map(fair)
    dd = daily.groupby("local_date").apply(lambda g: pd.Series({k: np.average(g[k], weights=g.w) for k in ("ape_a", "ape_b")}))
    stat, p = diebold_mariano(dd.ape_b.values, dd.ape_a.values)
    reg = d.groupby("ba")[["ape_a", "ape_b"]].mean().assign(mw=fair)
    reg["change"] = reg.ape_b / reg.ape_a - 1
    big = reg[reg.mw >= BIG_REGION_MW]
    worst = big.change.idxmax()
    has_intervals = bool((d.p10_b < d.p90_b).any())
    rules = {
        "1_better_and_significant": bool(allw.ape_b < allw.ape_a and p < 0.05 and stat < 0),
        "2_better_on_holidays": bool(holw.ape_b < holw.ape_a),
        "3_no_big_region_worse_than_5pct": bool(big.change.max() <= MAX_REGRESSION),
        "4_coverage_78_82": (bool(COVERAGE[0] <= allw.in80_b <= COVERAGE[1]) if has_intervals else None),
    }
    return {
        "a": a_name, "b": b_name, "hours": int(len(d)), "days": int(d.local_date.nunique()),
        "first_day": str(d.local_date.min().date()), "last_day": str(d.local_date.max().date()),
        "mape": {"a": allw.ape_a, "b": allw.ape_b, "official": allw.ape_off},
        "mape_holiday": {"a": holw.ape_a, "b": holw.ape_b, "official": holw.ape_off, "days": int(d[d.hol].local_date.nunique())},
        "mape_normal": {"a": normw.ape_a, "b": normw.ape_b, "official": normw.ape_off},
        "coverage_80": {"a": allw.in80_a, "b": allw.in80_b},
        "dm_stat": stat, "p_value": p,
        "days_b_better": float((dd.ape_b < dd.ape_a).mean()),
        "regions_b_better": int((reg.change < 0).sum()), "regions": int(len(reg)),
        "worst_big_region": {"ba": worst, "change": float(big.change.max())},
        "rules": rules,
        "launch": all(v for v in rules.values() if v is not None) and None not in rules.values(),
    }


if __name__ == "__main__":
    r = compare(*sys.argv[1:3])
    pct = lambda x: f"{x * 100:.2f}%"  # noqa: E731
    print(f"{r['a']} vs {r['b']}: {r['days']} days {r['first_day']}..{r['last_day']}, {r['hours']:,} region-hours")
    for k in ("mape", "mape_normal", "mape_holiday"):
        print(f"  {k:13s} a {pct(r[k]['a'])}  b {pct(r[k]['b'])}  official {pct(r[k]['official'])}")
    print(f"  DM {r['dm_stat']:.2f}, p={r['p_value']:.4f}; b better on {r['days_b_better']:.0%} of days, "
          f"in {r['regions_b_better']}/{r['regions']} regions; worst big region {r['worst_big_region']}")
    print(f"  coverage a {pct(r['coverage_80']['a'])} b {pct(r['coverage_80']['b'])}")
    print("  rules:", r["rules"], "-> LAUNCH" if r["launch"] else "-> no launch (yet)")
