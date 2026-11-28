from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import metrics as m  # noqa: E402
from alerts import deep_drawdown, quarterly_underperformance  # noqa: E402
from data_sources import classify_category, clean_nav_series, is_direct_growth_candidate  # noqa: E402


def geometric_series(annual: float, years: float = 8, start: str = "2015-01-01") -> pd.Series:
    idx = pd.bdate_range(start, periods=int(252 * years))
    t = (idx - idx[0]).days / 365.25
    return pd.Series(100 * (1 + annual) ** t, index=idx)


def test_rolling_cagr_recovers_constant_growth():
    s = geometric_series(0.12)
    r = m.rolling_cagr(s, 5)
    assert not r.empty
    assert r.index[0] >= s.index[0] + pd.Timedelta(days=5 * 365)
    assert np.allclose(r.values, 0.12, atol=2e-3)


def test_rolling_stats_pct_beat():
    fund, bench = geometric_series(0.14), geometric_series(0.10)
    stats = m.rolling_return_stats(fund, bench, 3)
    assert stats["pct_beat"] == pytest.approx(100.0)
    assert stats["mean_excess"] == pytest.approx(0.04, abs=3e-3)
    assert stats["n_obs"] > 0


def test_max_drawdown_and_current():
    idx = pd.bdate_range("2020-01-01", periods=6)
    s = pd.Series([100, 120, 90, 60, 80, 130], index=idx, dtype=float)
    assert m.max_drawdown(s, None) == pytest.approx(-0.5)
    assert m.current_drawdown(s) == pytest.approx(0.0)
    flag, cur, _ = deep_drawdown(s.iloc[:5], 0.25)
    assert flag and cur == pytest.approx(80 / 120 - 1)


def test_sortino_positive_for_noisy_uptrend():
    rng = np.random.default_rng(0)
    idx = pd.bdate_range("2016-01-01", periods=252 * 6)
    r = rng.normal(0.15 / 252, 0.01, len(idx))
    s = pd.Series(100 * np.cumprod(1 + r), index=idx)
    val = m.sortino_ratio(s, 0.065, 5)
    assert math.isfinite(val) and val > 0
    assert m.sortino_ratio(geometric_series(0.10), 0.065, 5) != m.sortino_ratio(s, 0.065, 5)


def test_downside_capture_half_beta():
    rng = np.random.default_rng(1)
    idx = pd.bdate_range("2016-01-01", periods=252 * 6)
    br = rng.normal(0.0004, 0.012, len(idx))
    bench = pd.Series(100 * np.cumprod(1 + br), index=idx)
    fund = pd.Series(100 * np.cumprod(1 + 0.5 * br), index=idx)
    dc = m.capture_ratio(fund, bench, "down", 5)
    assert 40 < dc < 60
    assert m.capture_ratio(bench, bench, "down", 5) == pytest.approx(100.0)


def test_compute_fund_metrics_requires_history():
    short = geometric_series(0.1, years=3)
    assert m.compute_fund_metrics(short, short) is None
    full = m.compute_fund_metrics(geometric_series(0.12), geometric_series(0.10))
    assert full is not None and full["roll5_pct_beat"] == pytest.approx(100.0)


def test_composite_scores_bounds_and_order():
    rows = []
    for i, cat in enumerate(["Large Cap"] * 4 + ["Mid Cap"] * 3):
        q = i % 4
        rows.append(dict(scheme_code=i, category=cat, roll5_pct_beat=10 * q, roll5_median_excess=0.01 * q,
                         roll5_min=0.02 * q, downside_capture=100 - 10 * q, max_drawdown_5y=-0.4 + 0.05 * q,
                         sortino_5y=0.2 * q, roll3_excess_trailing_1y=0.01 * q, roll3_latest_excess=0.01 * q))
    out = m.composite_scores(pd.DataFrame(rows))
    assert out["composite_score"].between(0, 100).all()
    large = out[out["category"] == "Large Cap"].set_index("scheme_code")
    assert large.loc[3, "composite_score"] == pytest.approx(100.0)
    assert large.loc[0, "composite_score"] == pytest.approx(0.0)
    assert large.loc[3, "rank_in_category"] == 1


def test_percentile_score_handles_nan():
    s = pd.Series([1.0, np.nan, 3.0])
    out = m.percentile_score(s)
    assert out.tolist() == [0.0, 0.5, 1.0]
    assert m.percentile_score(pd.Series([5.0, 1.0]), higher_is_better=False).tolist() == [0.0, 1.0]


def test_quarterly_underperformance_flag():
    fund, bench = geometric_series(0.06), geometric_series(0.12)
    flag, table = quarterly_underperformance(fund, bench, 4)
    assert flag and len(table) == 4
    flag2, _ = quarterly_underperformance(bench, fund, 4)
    assert not flag2


def test_clean_nav_removes_spikes_and_bad_values():
    idx = pd.bdate_range("2021-01-01", periods=6)
    raw = pd.Series(["10", "10.1", "25", "10.2", "0", "10.3"], index=idx)
    out = clean_nav_series(raw)
    assert 25 not in out.values and 0 not in out.values
    assert out.is_monotonic_increasing


def test_universe_filters():
    assert is_direct_growth_candidate("Parag Parikh Flexi Cap Fund - Direct Plan - Growth")
    assert not is_direct_growth_candidate("XYZ Flexi Cap Fund - Regular Plan - Growth")
    assert not is_direct_growth_candidate("XYZ Flexi Cap Fund - Direct Plan - IDCW")
    assert not is_direct_growth_candidate("XYZ Nifty 50 Index Fund - Direct Plan - Growth")
    assert classify_category("Equity Scheme - Large Cap Fund") == "Large Cap"
    assert classify_category("Equity Scheme - Large & Mid Cap Fund") == "Large & Mid Cap"
    assert classify_category("Equity Schemes - Large and Mid Cap Fund") == "Large & Mid Cap"
    assert classify_category("Equity Scheme - Contra Fund") == "Value/Contra"
    assert classify_category("Equity Scheme - Sectoral/ Thematic") is None
    assert classify_category("Debt Scheme - Liquid Fund") is None
