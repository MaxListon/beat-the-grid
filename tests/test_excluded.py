"""Regions left out of the live summary (forecasts/excluded.json): left out from their date on, with a
reason, while their forecasts and scores stay in the log and on the site."""
import json
from pathlib import Path

import pandas as pd
import pytest

from grid import site_data
from grid.config import FORECASTS, live_excluded
from grid.regions import REGIONS


@pytest.fixture
def site(tmp_path, monkeypatch):
    """Two headline regions (A big, B small) and one not in the headline (C), with SRP-style data
    for B: B is excluded from 2026-11-18 on."""
    data, fc = tmp_path / "data", tmp_path / "forecasts"
    data.mkdir()
    fc.mkdir()
    (data / "leaderboard.json").write_text(json.dumps([
        {"ba": "A", "mean_mw": 9000, "suspect_official": False},
        {"ba": "B", "mean_mw": 1000, "suspect_official": False},
        {"ba": "C", "mean_mw": 5000, "suspect_official": True}]))
    (fc / "excluded.json").write_text(json.dumps({"B": {"from": "2026-11-18", "reason": "bad demand data"}}))
    monkeypatch.setattr(site_data, "SITE_DATA", data)
    monkeypatch.setattr(site_data, "FORECASTS", fc)
    rows = []
    for date in ("2026-11-17", "2026-11-18", "2026-11-19"):
        rows += [{"date": date, "ba": "A", "hours": 24, "mape_ours": 0.03, "mape_official": 0.04, "in_80": 0.8},
                 {"date": date, "ba": "B", "hours": 24, "mape_ours": 0.30, "mape_official": 0.50, "in_80": 0.2},
                 {"date": date, "ba": "C", "hours": 24, "mape_ours": 0.02, "mape_official": 0.20, "in_80": 0.9}]
    return pd.DataFrame(rows)


def test_excluded_region_counts_only_before_its_date(site):
    by_day = {d["date"]: d for d in site_data.daily_record(site)}
    assert by_day["2026-11-17"]["regions"] == 2                       # A and B (C is never in the headline)
    assert by_day["2026-11-17"]["mape_ours"] == pytest.approx(0.9 * 0.03 + 0.1 * 0.30)
    for day in ("2026-11-18", "2026-11-19"):                         # from B's date on: A alone
        assert by_day[day]["regions"] == 1
        assert by_day[day]["regions_won"] == 1
        assert by_day[day]["mape_ours"] == pytest.approx(0.03)
        assert by_day[day]["mape_official"] == pytest.approx(0.04)


def test_weekly_summary_leaves_out_the_excluded_region(site):
    w = site_data.weekly_summary(site)
    assert w["regions"] == 2                                         # B still counts on 2026-11-17
    late = site_data.weekly_summary(pd.concat([site, site.assign(date="2026-11-20")], ignore_index=True).query("date >= '2026-11-18'"))
    assert late["regions"] == 1 and late["best"]["ba"] == "A" and late["worst"]["ba"] == "A"


def test_scores_are_kept_not_dropped(site):
    """Excluding a region changes the summary only: its rows stay in the scores the site lists."""
    before = site.copy()
    site_data.daily_record(site)
    pd.testing.assert_frame_equal(site, before)


def test_excluded_file_is_well_formed():
    """Every entry names a real region, a valid date inside the live record, and a reason."""
    ex = live_excluded(FORECASTS)
    assert ex, "forecasts/excluded.json should list SRP"
    first_scored = pd.read_csv(FORECASTS / "live_scores.csv").date.min()
    for ba, v in ex.items():
        assert ba in REGIONS
        assert set(v) == {"from", "reason"}
        assert pd.Timestamp(v["from"]).strftime("%Y-%m-%d") == v["from"] >= first_scored
        assert len(v["reason"]) > 40


def test_no_file_means_no_exclusions(tmp_path):
    assert live_excluded(tmp_path) == {}
    assert live_excluded(Path(tmp_path / "missing")) == {}


def test_published_site_data_follows_the_rule():
    """The committed live.json lists every excluded region with its reason, still carries its scores, and
    its daily record counts no excluded region from that region's date on."""
    from grid.config import SITE_DATA
    live = json.loads((SITE_DATA / "live.json").read_text())
    ex = live_excluded(FORECASTS)
    assert {d["ba"]: {"from": d["from"], "reason": d["reason"]} for d in live["excluded"]} == ex
    listed = {r["ba"] for r in live["regions"]}
    assert set(ex) <= listed                                         # scores kept, not hidden
    scores = pd.read_csv(FORECASTS / "live_scores.csv")
    counted = site_data._counted(scores)
    for ba, v in ex.items():
        assert not ((counted.ba == ba) & (counted.date >= v["from"])).any()
    per_day = counted.groupby("date").size()
    for d in live["by_day"]:
        assert d["regions"] == per_day[d["date"]]
