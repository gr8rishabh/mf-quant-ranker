"""Quantitative scoring engine.

All functions take NAV / index level series indexed by a sorted
``DatetimeIndex`` (trading days, gaps allowed) and return plain floats or
series, so they are easy to unit-test and reuse from the dashboard.

Definitions
-----------
Rolling N-year CAGR
    For every trading date t with a price available N years earlier,
    ``(P_t / P_{t-N}) ** (1/N) - 1``. P_{t-N} is the last available price on or
    before the calendar date exactly N*365.25 days earlier, so weekends and
    holidays are handled without look-ahead.

Sortino ratio
    ``(CAGR - Rf) / DD`` over the trailing lookback window, where DD is the
    annualised downside deviation of daily returns below the daily equivalent
    of Rf: ``sqrt(mean(min(r - mar, 0)^2)) * sqrt(252)``.

Downside capture ratio (geometric, Morningstar convention)
    Over months where the benchmark return was negative:
    ``100 * ((prod(1+r_f))^(1/n) - 1) / ((prod(1+r_b))^(1/n) - 1)``.
    < 100 means the fund fell less than the benchmark in down months.

Maximum drawdown
    ``min(P_t / max_{s<=t} P_s - 1)`` over the trailing lookback window.
"""
from __future__ import annotations

import logging
from typing import Any

import numpy as np
import pandas as pd

import config
from config import ScoringConfig

log = logging.getLogger(__name__)

DAYS_PER_YEAR = 365.25


# --------------------------------------------------------------------------- #
# Primitive calculations
# --------------------------------------------------------------------------- #
def _validate(series: pd.Series) -> pd.Series:
    s = series.dropna()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    if not isinstance(s.index, pd.DatetimeIndex):
        s.index = pd.DatetimeIndex(s.index)
    return s.astype("float64")


def history_years(series: pd.Series) -> float:
    s = series.dropna()
    if len(s) < 2:
        return 0.0
    return (s.index[-1] - s.index[0]).days / DAYS_PER_YEAR


def trailing_window(series: pd.Series, years: float) -> pd.Series:
    s = _validate(series)
    if s.empty:
        return s
    start = s.index[-1] - pd.Timedelta(days=round(years * DAYS_PER_YEAR))
    # Include the last observation on/before `start` so the window spans the full period.
    anchor = s.index.searchsorted(start, side="right") - 1
    return s.iloc[max(anchor, 0):]


def cagr(series: pd.Series) -> float:
    s = _validate(series)
    yrs = history_years(s)
    if yrs <= 0 or s.iloc[0] <= 0:
        return float("nan")
    return float((s.iloc[-1] / s.iloc[0]) ** (1.0 / yrs) - 1.0)


def rolling_cagr(series: pd.Series, years: float) -> pd.Series:
    """Daily rolling N-year CAGR evaluated on the series' own trading dates."""
    s = _validate(series)
    if s.empty:
        return pd.Series(dtype="float64")
    window_days = int(round(years * DAYS_PER_YEAR))
    calendar = s.asfreq("D").ffill()
    past = calendar.shift(window_days)
    exact_years = window_days / DAYS_PER_YEAR
    rolled = (calendar / past) ** (1.0 / exact_years) - 1.0
    return rolled.reindex(s.index).dropna().rename(f"roll_{years:g}y")


def align_to(target_index: pd.DatetimeIndex, series: pd.Series, tolerance_days: int = 7) -> pd.Series:
    """As-of align ``series`` onto ``target_index`` (last value within tolerance)."""
    s = _validate(series)
    if s.empty:
        return pd.Series(np.nan, index=target_index)
    return s.reindex(target_index, method="ffill", tolerance=pd.Timedelta(days=tolerance_days))


def rolling_return_stats(fund: pd.Series, bench: pd.Series, years: float) -> dict[str, float]:
    """Distribution of rolling CAGR and how often it beat the benchmark."""
    f = rolling_cagr(fund, years)
    keys = ("mean", "median", "min", "max", "std", "pct_beat", "mean_excess",
            "median_excess", "latest", "latest_excess", "excess_trailing_1y", "n_obs")
    out: dict[str, float] = {k: float("nan") for k in keys}
    if f.empty:
        out["n_obs"] = 0.0
        return out
    out.update(mean=float(f.mean()), median=float(f.median()), min=float(f.min()),
               max=float(f.max()), std=float(f.std(ddof=1)) if len(f) > 1 else 0.0,
               latest=float(f.iloc[-1]), n_obs=float(len(f)))

    b = align_to(f.index, rolling_cagr(bench, years))
    excess = (f - b).dropna()
    if not excess.empty:
        out.update(
            pct_beat=float((excess > 0).mean() * 100.0),
            mean_excess=float(excess.mean()),
            median_excess=float(excess.median()),
            latest_excess=float(excess.iloc[-1]),
        )
        last_year = excess[excess.index > excess.index[-1] - pd.Timedelta(days=365)]
        out["excess_trailing_1y"] = float(last_year.mean())
    return out


def daily_returns(series: pd.Series) -> pd.Series:
    return _validate(series).pct_change().dropna()


def sortino_ratio(series: pd.Series, risk_free_rate: float = 0.065,
                  lookback_years: float | None = 5.0, periods_per_year: int = 252) -> float:
    s = trailing_window(series, lookback_years) if lookback_years else _validate(series)
    if len(s) < 30:
        return float("nan")
    ann_return = cagr(s)
    r = s.pct_change().dropna()
    mar_daily = (1.0 + risk_free_rate) ** (1.0 / periods_per_year) - 1.0
    shortfall = np.minimum(r.values - mar_daily, 0.0)
    downside_dev = float(np.sqrt(np.mean(shortfall ** 2)) * np.sqrt(periods_per_year))
    if downside_dev == 0 or not np.isfinite(downside_dev):
        return float("nan")
    return float((ann_return - risk_free_rate) / downside_dev)


def annualised_volatility(series: pd.Series, lookback_years: float | None = 5.0,
                          periods_per_year: int = 252) -> float:
    s = trailing_window(series, lookback_years) if lookback_years else _validate(series)
    r = s.pct_change().dropna()
    return float(r.std(ddof=1) * np.sqrt(periods_per_year)) if len(r) > 1 else float("nan")


def monthly_returns(series: pd.Series) -> pd.Series:
    s = _validate(series)
    return s.resample("ME").last().pct_change().dropna()


def capture_ratio(fund: pd.Series, bench: pd.Series, side: str = "down",
                  lookback_years: float | None = 5.0, min_months: int = 6) -> float:
    """Geometric up/down capture ratio from month-end returns (in %)."""
    if side not in ("up", "down"):
        raise ValueError("side must be 'up' or 'down'")
    f = trailing_window(fund, lookback_years) if lookback_years else _validate(fund)
    b = _validate(bench)
    if f.empty or b.empty:
        return float("nan")
    b = b[b.index >= f.index[0] - pd.Timedelta(days=40)]
    fm, bm = monthly_returns(f), monthly_returns(b)
    joined = pd.concat([fm.rename("f"), bm.rename("b")], axis=1, join="inner").dropna()
    mask = joined["b"] < 0 if side == "down" else joined["b"] > 0
    sel = joined[mask]
    n = len(sel)
    if n < min_months:
        return float("nan")
    f_geo = np.prod(1.0 + sel["f"].values) ** (1.0 / n) - 1.0
    b_geo = np.prod(1.0 + sel["b"].values) ** (1.0 / n) - 1.0
    if b_geo == 0:
        return float("nan")
    return float(100.0 * f_geo / b_geo)


def drawdown_series(series: pd.Series) -> pd.Series:
    s = _validate(series)
    return (s / s.cummax() - 1.0).rename("drawdown")


def max_drawdown(series: pd.Series, lookback_years: float | None = 5.0) -> float:
    s = trailing_window(series, lookback_years) if lookback_years else _validate(series)
    if len(s) < 2:
        return float("nan")
    return float(drawdown_series(s).min())


def current_drawdown(series: pd.Series) -> float:
    dd = drawdown_series(series)
    return float(dd.iloc[-1]) if not dd.empty else float("nan")


def growth_of_investment(series: pd.Series, amount: float = 1_000_000.0,
                         start: pd.Timestamp | None = None) -> pd.Series:
    s = _validate(series)
    if start is not None:
        s = s[s.index >= start]
    if s.empty:
        return s
    return (s / s.iloc[0] * amount).rename("value")


# --------------------------------------------------------------------------- #
# Per-fund metric bundle
# --------------------------------------------------------------------------- #
def compute_fund_metrics(nav: pd.Series, bench: pd.Series,
                         cfg: ScoringConfig = config.SCORING) -> dict[str, Any] | None:
    """All raw metrics for a fund, or ``None`` if it lacks sufficient history."""
    nav = _validate(nav)
    yrs = history_years(nav)
    if yrs < cfg.min_history_years:
        return None
    bench = _validate(bench)

    r5 = rolling_return_stats(nav, bench, 5.0)
    r3 = rolling_return_stats(nav, bench, 3.0)
    lb = cfg.lookback_years
    window = trailing_window(nav, lb)
    return {
        "history_years": yrs,
        "as_of": nav.index[-1],
        "latest_nav": float(nav.iloc[-1]),
        "cagr_1y": cagr(trailing_window(nav, 1.0)),
        "cagr_3y": cagr(trailing_window(nav, 3.0)),
        "cagr_5y": cagr(window),
        "cagr_since_inception": cagr(nav),
        "volatility_5y": annualised_volatility(nav, lb, cfg.trading_days),
        "roll5_mean": r5["mean"], "roll5_median": r5["median"], "roll5_min": r5["min"],
        "roll5_max": r5["max"], "roll5_std": r5["std"], "roll5_pct_beat": r5["pct_beat"],
        "roll5_mean_excess": r5["mean_excess"], "roll5_median_excess": r5["median_excess"],
        "roll5_n_obs": r5["n_obs"],
        "roll3_mean": r3["mean"], "roll3_median": r3["median"], "roll3_min": r3["min"],
        "roll3_pct_beat": r3["pct_beat"], "roll3_mean_excess": r3["mean_excess"],
        "roll3_latest": r3["latest"], "roll3_latest_excess": r3["latest_excess"],
        "roll3_excess_trailing_1y": r3["excess_trailing_1y"],
        "sortino_5y": sortino_ratio(nav, cfg.risk_free_rate, lb, cfg.trading_days),
        "downside_capture": capture_ratio(nav, bench, "down", lb, cfg.min_capture_months),
        "upside_capture": capture_ratio(nav, bench, "up", lb, cfg.min_capture_months),
        "max_drawdown_5y": max_drawdown(nav, lb),
        "current_drawdown": current_drawdown(nav),
    }


# --------------------------------------------------------------------------- #
# Composite score
# --------------------------------------------------------------------------- #
def percentile_score(values: pd.Series, higher_is_better: bool = True) -> pd.Series:
    """Map values to [0, 1] by rank within the group (robust to outliers).

    Best value -> 1.0, worst -> 0.0, ties averaged. Missing values get the
    neutral 0.5 so a single unavailable metric neither rewards nor punishes.
    """
    valid = values.astype("float64").replace([np.inf, -np.inf], np.nan).dropna()
    out = pd.Series(0.5, index=values.index, dtype="float64")
    if len(valid) <= 1:
        return out
    ranks = valid.rank(method="average", ascending=higher_is_better)
    out.loc[valid.index] = (ranks - 1.0) / (len(valid) - 1.0)
    return out


def _block(group: pd.DataFrame, weights: dict[str, float], lower_is_better: set[str]) -> pd.Series:
    total = pd.Series(0.0, index=group.index)
    for col, w in weights.items():
        total += w * percentile_score(group[col], higher_is_better=col not in lower_is_better)
    return total


def composite_scores(metrics: pd.DataFrame, cfg: ScoringConfig = config.SCORING,
                     category_col: str = "category") -> pd.DataFrame:
    """Add block scores, a 0-100 composite score and category rank.

    Every metric is normalised *within its SEBI category*, so a small-cap fund
    is only compared with other small-cap funds.
    """
    if metrics.empty:
        return metrics.copy()
    df = metrics.copy()
    lower_better = {"downside_capture"}
    parts = []
    for _, grp in df.groupby(category_col, sort=False):
        blocks = pd.DataFrame(index=grp.index)
        blocks["score_consistency"] = _block(grp, cfg.consistency_sub, lower_better)
        blocks["score_downside"] = _block(grp, cfg.downside_sub, lower_better)
        blocks["score_sortino"] = percentile_score(grp["sortino_5y"], True)
        blocks["score_momentum"] = _block(grp, cfg.momentum_sub, lower_better)
        parts.append(blocks)
    blocks = pd.concat(parts).loc[df.index]
    df = df.join(blocks)
    df["composite_score"] = 100.0 * (
        cfg.w_consistency_5y * df["score_consistency"]
        + cfg.w_downside * df["score_downside"]
        + cfg.w_sortino * df["score_sortino"]
        + cfg.w_momentum_3y * df["score_momentum"]
    )
    for col in ("score_consistency", "score_downside", "score_sortino", "score_momentum"):
        df[col] = 100.0 * df[col]
    df["category_size"] = df.groupby(category_col)[category_col].transform("size")
    df["rank_in_category"] = (
        df.groupby(category_col)["composite_score"].rank(method="min", ascending=False).astype("int64")
    )
    return df.sort_values([category_col, "rank_in_category"]).reset_index(drop=True)
