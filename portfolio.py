"""Portfolio review: check every fund you hold against its benchmark and peers.

Input is an Excel/CSV export from any platform (Groww, INDmoney, Paytm Money,
ET Money, Kuvera, a personal sheet...). Columns are detected automatically;
the only required one is the fund name. ISIN, units, invested amount, current
value and an mfapi scheme code are used when present.

For each holding the review:

* matches the exact scheme and plan (Direct / Regular, Growth / IDCW) using
  ISIN first, then fuzzy name matching against the full AMFI scheme list,
* measures the plan you actually hold against its benchmark: 1/3/5Y CAGR,
  latest 3Y rolling excess, % of 5Y windows beating the benchmark, downside
  capture, drawdown and the 4-consecutive-quarter underperformance test,
* looks up the fund's composite score and category rank (Large / Flexi / Mid
  / Small Cap) via its Direct-Growth twin,
* for Regular plans, measures the return gap versus the Direct plan of the
  same fund and turns it into an estimated rupee cost per year,
* assigns a rule-based signal - On track / Watch / Underperforming - with the
  reasons spelled out, and lists the top-ranked funds in the same category.

These are screening signals computed from past data, not investment advice.

Privacy: holdings are processed in memory. The CLI writes a report only to the
local ``reports/`` folder (git-ignored); the dashboard never writes them.

Usage::

    python portfolio.py my_portfolio/holdings.xlsx      # review -> reports/
    python portfolio.py --template                      # blank template CSV
"""
from __future__ import annotations

import argparse
import io
import logging
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd
from rapidfuzz import fuzz, process

import config
from alerts import quarterly_underperformance
from data_sources import DataSourceError, MFApiClient, SchemeDetail, classify_category
from metrics import (cagr, capture_ratio, current_drawdown, history_years, max_drawdown,
                     rolling_return_stats, trailing_window)
from storage import Store

log = logging.getLogger("portfolio")

DetailFn = Callable[[int], "SchemeDetail | None"]
BenchFn = Callable[[str], pd.Series]

TEMPLATE_COLUMNS = ["Fund Name", "ISIN", "Units", "Invested Amount", "Current Value", "Scheme Code"]
SIGNAL_ORDER = ["Underperforming", "Watch", "On track", "Too new", "Not assessed"]
INACTIVE_DAYS = 30

# --------------------------------------------------------------------------- #
# Reading messy exports
# --------------------------------------------------------------------------- #
# Checked in this order; the first matching header wins for each field.
_FIELD_PATTERNS: list[tuple[str, list[str]]] = [
    ("scheme_code", [r"scheme\s*code", r"amfi\s*code", r"^code$"]),
    ("isin", [r"\bisin\b"]),
    ("name", [r"scheme\s*name", r"fund\s*name", r"^scheme$", r"^fund$", r"^name$", r"instrument",
              r"^security", r"mutual\s*fund", r"scheme", r"fund"]),
    ("units", [r"^units?\b", r"units?\s*(held|balance)", r"balance\s*units", r"quantity", r"^qty", r"units"]),
    ("invested", [r"invested", r"investment", r"inv\.?\s*cost", r"cost\s*value", r"total\s*cost",
                  r"purchase\s*value", r"buy\s*value", r"amount", r"^cost$"]),
    ("current_value", [r"current\s*value", r"market\s*value", r"present\s*value", r"valuation",
                       r"current\s*amount", r"^value$", r"current"]),
]
# Header words that disqualify a column for numeric fields (per-unit or derived columns).
_NUMERIC_EXCLUDE = re.compile(r"avg|average|nav|price|%|date|xirr|return|gain|p\s*&\s*l|pnl|profit|loss|cagr")


def _norm_header(h: Any) -> str:
    return " ".join(str(h).strip().lower().replace("\n", " ").split())


def _map_columns(headers: list[Any]) -> dict[str, int]:
    norm = [_norm_header(h) for h in headers]
    taken: set[int] = set()
    mapping: dict[str, int] = {}
    for field_name, patterns in _FIELD_PATTERNS:
        numeric = field_name in ("units", "invested", "current_value")
        for pat in patterns:
            for i, h in enumerate(norm):
                if i in taken or not h or h == "nan":
                    continue
                if numeric and _NUMERIC_EXCLUDE.search(h):
                    continue
                if re.search(pat, h):
                    mapping[field_name] = i
                    taken.add(i)
                    break
            if field_name in mapping:
                break
    return mapping


def _to_number(value: Any) -> float:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return np.nan
    if isinstance(value, (int, float, np.number)):
        return float(value)
    s = str(value).strip()
    if not s or s in {"-", "--", "NA", "N/A", "nan"}:
        return np.nan
    neg = s.startswith("(") and s.endswith(")")
    s = re.sub(r"(?i)rs\.?|inr|₹|,|\s|\(|\)", "", s)
    try:
        return -float(s) if neg else float(s)
    except ValueError:
        return np.nan


def _raw_tables(data: bytes, filename: str) -> list[pd.DataFrame]:
    suffix = Path(filename).suffix.lower()
    if suffix in (".xlsx", ".xlsm", ".xls"):
        sheets = pd.read_excel(io.BytesIO(data), header=None, sheet_name=None, dtype=object)
        return list(sheets.values())
    for enc in ("utf-8-sig", "latin-1"):
        try:
            return [pd.read_csv(io.BytesIO(data), header=None, dtype=str, sep=None, engine="python",
                                encoding=enc, skip_blank_lines=True)]
        except (UnicodeDecodeError, pd.errors.ParserError):
            continue
    raise ValueError("Could not read the file as CSV")


def read_holdings(data: bytes, filename: str) -> pd.DataFrame:
    """Parse an export into columns: input_name, isin, units, invested, current_value, scheme_code."""
    for raw in _raw_tables(data, filename):
        raw = raw.dropna(how="all").dropna(axis=1, how="all").reset_index(drop=True)
        for hdr in range(min(40, len(raw))):
            mapping = _map_columns(list(raw.iloc[hdr]))
            if "name" in mapping and len(mapping) >= 2:
                body = raw.iloc[hdr + 1:]
                names = body.iloc[:, mapping["name"]].astype(str).str.replace(r"\s+", " ", regex=True)
                out = pd.DataFrame({"input_name": names.str.strip()})
                out["isin"] = (body.iloc[:, mapping["isin"]].astype(str).str.strip().str.upper()
                               if "isin" in mapping else None)
                for col in ("units", "invested", "current_value", "scheme_code"):
                    out[col] = body.iloc[:, mapping[col]].map(_to_number) if col in mapping else np.nan
                bad = (out["input_name"].str.lower().isin({"", "nan", "none"})
                       | out["input_name"].str.match(r"(?i)^\s*(grand\s*)?(sub\s*)?total\b")
                       | out["input_name"].str.fullmatch(r"[\d.,\s-]+"))
                out = out[~bad].reset_index(drop=True)
                out.loc[~out["isin"].astype(str).str.match(r"^IN[A-Z0-9]{10}$"), "isin"] = None
                out["scheme_code"] = out["scheme_code"].astype("Int64")
                if not out.empty:
                    return out
    raise ValueError("No holdings table found. The file needs a column like 'Fund Name' or 'Scheme Name'.")


def template_csv() -> bytes:
    sample = pd.DataFrame([
        ["Parag Parikh Flexi Cap Fund - Direct Plan - Growth", "INF879O01027", 1520.35, 100000, 145000, ""],
        ["HDFC Mid-Cap Opportunities Fund - Regular Plan - Growth", "", "", 50000, 78000, ""],
    ], columns=TEMPLATE_COLUMNS)
    return sample.to_csv(index=False).encode()


# --------------------------------------------------------------------------- #
# Name normalisation and scheme matching
# --------------------------------------------------------------------------- #
_ABBREV = {"dir": "direct", "reg": "regular", "gr": "growth", "grth": "growth", "gwth": "growth",
           "opt": "option", "pru": "prudential", "pl": "plan", "oppor": "opportunities",
           "opp": "opportunities", "midcap": "mid cap", "smallcap": "small cap", "largecap": "large cap",
           "flexicap": "flexi cap", "multicap": "multi cap", "mfg": "manufacturing",
           "infra": "infrastructure", "fin": "financial", "cum": "growth", "cumulative": "growth",
           "tech": "technology"}
_PLAN_TOKENS = {"direct", "regular", "plan", "growth", "option", "fund", "scheme", "the", "mf", "mutual",
                "idcw", "dividend", "payout", "reinvestment", "reinvest", "bonus", "erstwhile", "formerly",
                "known", "as", "of", "and", "g", "series"}
_IDCW_TOKENS = {"idcw", "dividend", "payout", "bonus"}
# Distributor annotations such as "(SIP Inactive)", "(STP Active)", "(Lock-in)".
_ANNOTATION = re.compile(r"\([^)]*\b(?:sip|stp|swp|active|inactive|lock[\s-]?in|locked)\b[^)]*\)", re.I)


def normalize(name: str) -> str:
    s = _ANNOTATION.sub(" ", str(name)).lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(_ABBREV.get(t, t) for t in s.split())


def base_name(name: str) -> str:
    return " ".join(t for t in normalize(name).split() if t not in _PLAN_TOKENS)


def plan_of(name: str) -> str | None:
    toks = set(normalize(name).split())
    if "direct" in toks:
        return "Direct"
    if "regular" in toks:
        return "Regular"
    return None


def option_of(name: str) -> str:
    return "IDCW" if set(normalize(name).split()) & _IDCW_TOKENS else "Growth"


def _token_subset(a: str, b: str, token_cutoff: int = 85) -> bool:
    """True if every token of the shorter name fuzzily appears in the longer one.

    Handles renames that add or drop words ("HDFC Mid-Cap Opportunities" ->
    "HDFC Mid Cap") while rejecting different funds that merely share an AMC
    prefix ("PSU Equity" vs "Equity & Debt").
    """
    ta, tb = a.split(), b.split()
    small, large = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(small) < 3 and len(small) != len(large):
        return False  # "hdfc" alone is not distinctive
    # Category-defining words must agree: "Mid Cap" is never "Large & Mid Cap".
    sa, sb = set(ta), set(tb)
    if ({"large", "mid"} <= sa) != ({"large", "mid"} <= sb):
        return False
    if (sa & _DISCRIMINATING) - sb:
        return False
    if (sa ^ sb) & _NEVER_RENAMED:  # active vs index/ETF/hybrid/... in either direction
        return False
    return all(any(t == u or (len(t) > 3 and fuzz.ratio(t, u) >= token_cutoff) for u in large) for t in small)


_DISCRIMINATING = {"large", "mid", "small", "micro", "multi", "flexi", "focused", "value", "contra", "elss",
                   "index", "etf", "hybrid", "debt", "arbitrage", "balanced", "savings", "technology",
                   "banking", "pharma", "healthcare", "infrastructure", "consumption", "manufacturing",
                   "international", "global", "us", "asian", "dividend", "gold", "silver"}
# Words a fund never gains or loses through a rename.
_NEVER_RENAMED = {"index", "etf", "nifty", "sensex", "hybrid", "debt", "arbitrage", "savings", "gold", "silver",
                  "international", "global", "us", "fof"}


def _infer_bare_plans(details: list[SchemeDetail]) -> dict[int, str]:
    """Plan for codes whose name has no plan word: of two identically named Growth
    codes, Direct has the higher NAV (same logic as ``pipeline.assign_plans``)."""
    groups: dict[tuple[str, str], list[tuple[float, int]]] = {}
    for d in details:
        if plan_of(d.scheme_name) is None and not d.isin_div and not d.nav.empty:
            key = (base_name(d.scheme_name), d.fund_house.lower())
            groups.setdefault(key, []).append((float(d.nav.iloc[-1]), d.scheme_code))
    out: dict[int, str] = {}
    for items in groups.values():
        if len(items) == 2:
            items.sort()
            out[items[0][1]], out[items[1][1]] = "Regular", "Direct"
    return out


@dataclass(frozen=True)
class Resolution:
    scheme_code: int | None
    matched_name: str | None
    confidence: str          # high | medium | unmatched
    score: float
    note: str = ""
    plan: str | None = None  # Direct / Regular when known (incl. inferred for bare names)


class SchemeResolver:
    def __init__(self, schemes: pd.DataFrame, detail_fn: DetailFn,
                 now: pd.Timestamp | None = None) -> None:
        df = schemes[["scheme_code", "scheme_name"]].copy()
        df["scheme_code"] = df["scheme_code"].astype("int64")
        df["plan"] = df["scheme_name"].map(plan_of)
        df["option"] = df["scheme_name"].map(option_of)
        df["base"] = df["scheme_name"].map(base_name)
        self.df = df.reset_index(drop=True)
        self.codes = set(self.df["scheme_code"])
        self.isin_map: dict[str, int] = {}
        for col in ("isin_div", "isin_growth"):  # growth last so it wins on clashes
            if col in schemes.columns:
                for isin, code in zip(schemes[col], schemes["scheme_code"]):
                    if isinstance(isin, str) and len(isin) == 12:
                        self.isin_map[isin.upper()] = int(code)
        self.detail_fn = detail_fn
        self.now = now or pd.Timestamp.now().normalize()

    def _active_detail(self, code: int) -> SchemeDetail | None:
        detail = self.detail_fn(int(code))
        if detail is None or detail.nav.empty:
            return None
        if (self.now - detail.nav.index[-1]).days > INACTIVE_DAYS:
            return None
        return detail

    def _plan_by_siblings(self, detail: SchemeDetail) -> str | None:
        """Direct/Regular for a bare-named code, by comparing with its namesakes."""
        if plan_of(detail.scheme_name) is not None:
            return plan_of(detail.scheme_name)
        same = self.df[(self.df["base"] == base_name(detail.scheme_name)) & self.df["plan"].isna()]
        sibs = [d for d in (self._active_detail(c) for c in same["scheme_code"]) if d is not None]
        return _infer_bare_plans(sibs).get(detail.scheme_code)

    def resolve(self, name: str, isin: str | None = None, scheme_code: int | None = None,
                expected_nav: float | None = None) -> Resolution:
        if scheme_code is not None and not pd.isna(scheme_code):
            detail = self.detail_fn(int(scheme_code))
            if detail is not None:
                return Resolution(int(scheme_code), detail.scheme_name, "high", 100.0, "scheme code from file",
                                  self._plan_by_siblings(detail))
        if isin and isin in self.isin_map:
            code = self.isin_map[isin]
            detail = self.detail_fn(code)
            if detail is not None:
                return Resolution(code, detail.scheme_name, "high", 100.0, "matched by ISIN",
                                  self._plan_by_siblings(detail))

        q_base, q_plan, q_opt = base_name(name), plan_of(name), option_of(name)
        if not q_base:
            return Resolution(None, None, "unmatched", 0.0, "empty name")
        pool = self.df[self.df["option"] == q_opt]
        if q_plan == "Direct":
            pool = pool[pool["plan"] != "Regular"]   # explicit Direct names + bare names
        elif q_plan == "Regular":
            pool = pool[pool["plan"] != "Direct"]
        hits = process.extract(q_base, pool["base"].to_dict(), scorer=fuzz.token_set_ratio, limit=40)
        ranked = []
        for choice, s, key in hits:
            if not _token_subset(q_base, choice):
                continue  # e.g. "psu equity" vs "equity debt": different funds
            combined = 0.6 * s + 0.4 * fuzz.token_sort_ratio(q_base, choice)
            # AMFI names every Direct plan "Direct"; an unstated plan is the Regular plan.
            plan_pref = 1 if (q_plan is not None or pool.at[key, "plan"] != "Direct") else 0
            ranked.append((round(combined, 1), plan_pref, int(pool.at[key, "scheme_code"])))
        ranked.sort(reverse=True)
        best = hits[0][1] if hits else 0.0
        # Collect near-tied, active candidates (AMFI has duplicate and bare names).
        cands: list[tuple[float, int, SchemeDetail]] = []
        for sc, _, code in ranked[:12]:
            if sc < 75 or (cands and sc < cands[0][0] - 6):
                break
            detail = self._active_detail(code)
            if detail is None:
                continue  # merged / wound-up scheme with the same name
            if q_opt == "Growth" and detail.isin_div and plan_of(detail.scheme_name) is None:
                continue  # bare-named IDCW code
            cands.append((sc, code, detail))
        if not cands:
            return Resolution(None, None, "unmatched", round(best, 1),
                              "no confident match (renamed or unlisted fund?) - add its ISIN or Scheme Code")

        inferred = _infer_bare_plans([c[2] for c in cands])
        plan_for = {c[1]: plan_of(c[2].scheme_name) or inferred.get(c[1]) for c in cands}
        if q_plan:
            pool_c = [c for c in cands if plan_for[c[1]] == q_plan] or \
                     [c for c in cands if plan_for[c[1]] is None] or cands
        else:  # AMFI: a name without "Direct" is the Regular plan
            pool_c = [c for c in cands if plan_for[c[1]] != "Direct"] or cands

        nav_ok = False
        if expected_nav and expected_nav > 0:
            def nav_gap(c: tuple[float, int, SchemeDetail]) -> float:
                return abs(float(c[2].nav.iloc[-1]) / expected_nav - 1)
            close = sorted((c for c in cands if nav_gap(c) < 0.03), key=lambda c: (-c[0], nav_gap(c)))
            if close:
                pool_c, nav_ok = close, True
        sc, code, detail = pool_c[0]
        plan = plan_for.get(code)
        conf = "high" if sc >= 90 or nav_ok else "medium"
        note = "confirmed by NAV in your file" if nav_ok and len(cands) > 1 else ""
        if q_plan is None and not nav_ok:
            note = f"plan not stated in file; assumed {plan or 'Regular'} plan"
            conf = "medium"
        return Resolution(code, detail.scheme_name, conf, sc, note, plan)


# --------------------------------------------------------------------------- #
# Per-holding analysis
# --------------------------------------------------------------------------- #
def _window_cagr(nav: pd.Series, years: float) -> float:
    return cagr(trailing_window(nav, years)) if history_years(nav) >= years - 0.02 else np.nan


def holding_metrics(nav: pd.Series, bench: pd.Series) -> dict[str, Any]:
    hy = history_years(nav)
    bench = bench[bench.index <= nav.index[-1]]
    m: dict[str, Any] = {"history_years": hy}
    for y in (1, 3, 5):
        m[f"cagr_{y}y"] = _window_cagr(nav, y)
        b = trailing_window(bench, y)
        b = b[b.index >= trailing_window(nav, y).index[0]] if not b.empty else b
        m[f"bench_cagr_{y}y"] = cagr(b) if hy >= y - 0.02 and len(b) > 1 else np.nan
    m["excess_3y"] = m["cagr_3y"] - m["bench_cagr_3y"]
    r3 = rolling_return_stats(nav, bench, 3.0)
    r5 = rolling_return_stats(nav, bench, 5.0)
    m["roll3_latest_excess"] = r3["latest_excess"]
    m["roll3_pct_beat"] = r3["pct_beat"]
    m["roll5_pct_beat"] = r5["pct_beat"]
    lookback = 5.0 if hy >= 5 else max(hy, 1.0)
    m["downside_capture"] = capture_ratio(nav, bench, "down", lookback, min_months=6)
    m["max_drawdown_5y"] = max_drawdown(nav, 5.0)
    m["current_drawdown"] = current_drawdown(nav)
    flag, table = quarterly_underperformance(nav, bench, config.ALERT_UNDERPERF_QUARTERS)
    m["trailing_4q"] = bool(flag)
    # Kept for display: past-year return of fund vs benchmark at each quarter-end.
    m["quarter_checks"] = [
        {"date": d, "fund_1y": float(r.fund_1y), "bench_1y": float(r.bench_1y)}
        for d, r in table.dropna().iterrows()
    ] if not table.empty else []
    return m


def _is_theme(scheme_category: str) -> bool:
    raw = str(scheme_category).lower()
    return "sectoral" in raw or "thematic" in raw


def sector_benchmark(scheme_name: str, scheme_category: str) -> tuple[str, str] | None:
    """(symbol, label) of the sector index for a sectoral/thematic fund, else None."""
    if not _is_theme(scheme_category):
        return None
    name = normalize(scheme_name).replace("bank of india", " ")  # AMC name, not the sector
    if "manufacturing" in name and "infrastructure" in name:
        return None  # blended theme: no single sector index fits
    for pattern, sym, label in config.SECTOR_BENCHMARKS:
        if re.search(pattern, name):
            return sym, label
    return None


def _covers(series: pd.Series, nav: pd.Series, years: float) -> bool:
    if series is None or series.empty:
        return False
    return (series.index[0] <= nav.index[-1] - pd.Timedelta(days=round(years * 365.25))
            and series.index[-1] >= nav.index[-1] - pd.Timedelta(days=10))


def _market_context(f3: float, m3: float, s3: float, sector_label: str) -> str | None:
    """Fund vs the whole market, and how much of the gap is the sector itself."""
    if not all(pd.notna(x) for x in (f3, m3, s3)):
        return None
    gap = f3 - m3
    text = (f"Against the whole market (Nifty 500): grew {f3:.1%} vs {m3:.1%} a year over 3 years "
            f"({abs(gap) * 100:.1f}% a year {'behind' if gap < 0 else 'ahead'}). The {sector_label} index "
            f"itself grew {s3:.1%} a year")
    if gap < 0 and f3 >= s3:
        text += ", so the shortfall comes from the sector, not the fund manager"
    elif gap >= 0:
        text += ", so this sector bet has paid off over this period"
    else:
        text += ", so the fund trailed both its sector and the whole market"
    return text


def pick_benchmark(category: str | None, scheme_category: str, scheme_name: str) -> str | None:
    if category:
        return config.BENCHMARK_SYMBOLS.get(category, config.FALLBACK_BENCHMARK)
    raw, name = scheme_category.lower(), normalize(scheme_name)
    is_index = "index" in raw or "etf" in raw
    if not raw.startswith("equity") and not is_index:
        return None  # debt / hybrid / solution-oriented: equity benchmark not meaningful
    tracks_large_index = bool(re.search(r"\b(nifty 50|sensex|nifty100)\b", name)) and "next" not in name
    if ("large cap" in raw and "mid" not in raw) or tracks_large_index:
        return "^NSEI"
    return "^CRSLDX"


def _inr(value: float) -> str:
    """₹ with Indian digit grouping: 54960 -> '₹54,960', 1234567 -> '₹12,34,567'."""
    s = f"{abs(value):.0f}"
    if len(s) > 3:
        head, tail, groups = s[:-3], s[-3:], []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        s = ",".join(([head] if head else []) + groups) + "," + tail
    return f"{'-' if value < 0 else ''}₹{s}"


def assess(m: dict[str, Any], rank_row: pd.Series | None, bench_label: str) -> tuple[str, list[str]]:
    """Rule-based signal with human-readable reasons (negatives counted as points)."""
    if m.get("history_years", 0) < 3:
        return "Too new", [f"Only {m.get('history_years', 0):.1f} years of NAV history; judge after 3 years"]
    points, reasons = 0, []
    if m.get("trailing_4q"):
        points += 2
        reasons.append(f"Did worse than the {bench_label} over the past year, checked at each of the "
                       f"last 4 quarter-ends (see the table below)")
    elif m.get("quarter_checks"):
        behind = sum(1 for q in m["quarter_checks"] if q["fund_1y"] < q["bench_1y"])
        if behind:
            reasons.append(f"Did worse than the {bench_label} over the past year at {behind} of the last "
                           f"4 quarter-ends")
    if rank_row is not None:
        r, n, s = int(rank_row["rank_in_category"]), int(rank_row["category_size"]), rank_row["composite_score"]
        cat = rank_row["category"]
        if r / n > 0.75:
            points += 2
            reasons.append(f"Ranked {r} of {n} {cat} funds, in the bottom quarter (score {s:.0f}/100)")
        elif r / n > 0.5:
            points += 1
            reasons.append(f"Ranked {r} of {n} {cat} funds, in the lower half (score {s:.0f}/100)")
        else:
            where = "top quarter" if r / n <= 0.25 else "top half"
            reasons.append(f"Ranked {r} of {n} {cat} funds, in the {where} (score {s:.0f}/100)")
    f3, b3 = m.get("cagr_3y", np.nan), m.get("bench_cagr_3y", np.nan)
    ex = f3 - b3 if pd.notna(f3) and pd.notna(b3) else m.get("roll3_latest_excess", np.nan)
    if pd.notna(ex):
        if ex < 0:
            points += 1
        word = "slower" if ex < 0 else "faster"
        text = (f"Grew {abs(ex) * 100:.1f}% a year {word} than the {bench_label} over the last 3 years")
        if pd.notna(f3) and pd.notna(b3):
            diff = 1_000_000 * ((1 + f3) ** 3 - (1 + b3) ** 3)
            text += (f" ({f3:.1%} vs {b3:.1%} a year: ≈ {_inr(abs(diff))} "
                     f"{'less' if diff < 0 else 'more'} per ₹10 lakh invested)")
        reasons.append(text)
    pb = m.get("roll5_pct_beat", np.nan)
    if pd.notna(pb):
        if pb < 50:
            points += 1
        reasons.append(f"Beat the {bench_label} in {pb:.0f}% of all 5-year holding periods since launch")
    dd = m.get("current_drawdown", np.nan)
    if pd.notna(dd) and dd <= -config.ALERT_DRAWDOWN_THRESHOLD:
        points += 1
        reasons.append(f"Currently {abs(dd):.0%} below its highest-ever NAV")
    signal = "Underperforming" if points >= 3 else "Watch" if points >= 1 else "On track"
    return signal, reasons


def _same_window_gap(a: pd.Series, b: pd.Series, years: float = 3.0) -> float:
    """CAGR(a) - CAGR(b) over the same trailing window ending on their common last date."""
    end = min(a.index[-1], b.index[-1])
    a, b = a[a.index <= end], b[b.index <= end]
    if min(history_years(a), history_years(b)) < years - 0.02:
        years = min(history_years(a), history_years(b))
        if years < 1:
            return np.nan
    return cagr(trailing_window(a, years)) - cagr(trailing_window(b, years))


def _direct_twin(detail: SchemeDetail, plan: str, scores: pd.DataFrame) -> pd.Series | None:
    if scores.empty:
        return None
    if plan == "Direct" and option_of(detail.scheme_name) == "Growth":
        hit = scores[scores["scheme_code"] == detail.scheme_code]
        if not hit.empty:
            return hit.iloc[0]
    same_house = scores[scores["fund_house"].str.lower() == detail.fund_house.lower()]
    if same_house.empty:
        return None
    target = base_name(detail.scheme_name)
    sims = same_house["scheme_name"].map(lambda n: fuzz.token_sort_ratio(target, base_name(n)))
    best = sims.idxmax()
    return same_house.loc[best] if sims[best] >= 88 else None


@dataclass
class PortfolioReview:
    holdings: pd.DataFrame
    unmatched: pd.DataFrame
    summary: dict[str, Any] = field(default_factory=dict)


def analyse_portfolio(raw: pd.DataFrame, scores: pd.DataFrame, schemes: pd.DataFrame,
                      detail_fn: DetailFn, bench_fn: BenchFn) -> PortfolioReview:
    resolver = SchemeResolver(schemes, detail_fn)
    def implied_nav(r: Any) -> float | None:
        if pd.notna(r.units) and pd.notna(r.current_value) and r.units > 0 and r.current_value > 0:
            return float(r.current_value) / float(r.units)
        return None

    res = [resolver.resolve(r.input_name, r.isin, r.scheme_code, implied_nav(r))
           for r in raw.itertuples(index=False)]
    raw = raw.assign(scheme_code=[r.scheme_code for r in res], matched_name=[r.matched_name for r in res],
                     match_confidence=[r.confidence for r in res], match_note=[r.note for r in res],
                     resolved_plan=[r.plan for r in res])
    unmatched = raw[raw["scheme_code"].isna()][["input_name", "isin", "current_value", "match_note"]]
    matched = raw[raw["scheme_code"].notna()].copy()
    matched["scheme_code"] = matched["scheme_code"].astype("int64")

    # Merge the same scheme held in several folios / rows.
    grouped = matched.groupby("scheme_code", sort=False).agg(
        input_name=("input_name", lambda s: " | ".join(dict.fromkeys(s))),
        matched_name=("matched_name", "first"),
        match_confidence=("match_confidence", lambda s: min(s, key=["high", "medium"].index)),
        match_note=("match_note", "first"),
        resolved_plan=("resolved_plan", "first"),
        units=("units", lambda s: s.sum(min_count=1)),
        invested=("invested", lambda s: s.sum(min_count=1)),
        current_value=("current_value", lambda s: s.sum(min_count=1)),
    ).reset_index()

    rows: list[dict[str, Any]] = []
    for g in grouped.itertuples(index=False):
        detail = detail_fn(int(g.scheme_code))
        if detail is None or detail.nav.empty:
            continue
        nav = detail.nav
        plan = g.resolved_plan or plan_of(detail.scheme_name) or "Regular"
        category = classify_category(detail.scheme_category)
        value = g.current_value if pd.notna(g.current_value) else (
            g.units * float(nav.iloc[-1]) if pd.notna(g.units) else np.nan)
        row: dict[str, Any] = {
            "scheme_code": int(g.scheme_code), "input_name": g.input_name, "fund": detail.scheme_name,
            "fund_house": detail.fund_house, "match_confidence": g.match_confidence, "match_note": g.match_note,
            "plan": plan, "option": option_of(detail.scheme_name),
            "category": category or detail.scheme_category.replace("Equity Scheme - ", "").replace(" Fund", ""),
            "sebi_category": detail.scheme_category, "units": g.units, "invested": g.invested,
            "current_value": value, "latest_nav": float(nav.iloc[-1]), "nav_date": nav.index[-1],
        }
        row["gain"] = value - g.invested if pd.notna(value) and pd.notna(g.invested) else np.nan
        row["gain_pct"] = row["gain"] / g.invested if pd.notna(row["gain"]) and g.invested else np.nan

        sym = pick_benchmark(category, detail.scheme_category, detail.scheme_name)
        twin = _direct_twin(detail, plan, scores)
        if sym is None:
            row.update(signal="Not assessed", reasons="Not an equity fund - an equity benchmark comparison "
                                                      "doesn't apply", benchmark=None)
        else:
            own_sym, own_label = sym, config.BENCHMARK_LABELS.get(sym, sym)
            own_bench = bench_fn(sym)
            sector = sector_benchmark(detail.scheme_name, detail.scheme_category) if category is None else None
            if sector is not None:
                sector_series = bench_fn(sector[0])
                if _covers(sector_series, nav, 3.0):
                    own_sym, own_label = sector
                    own_bench = sector_series
                else:
                    sector = None  # index history too short (or not downloaded yet)
            m = holding_metrics(nav, own_bench)
            signal, reasons = assess(m, twin, own_label)

            # Separate "whole market" view: every equity fund vs the Nifty 500.
            mkt = m if own_sym == config.MARKET_BENCHMARK else holding_metrics(nav, bench_fn(config.MARKET_BENCHMARK))
            row["excess_3y_market"] = mkt["excess_3y"]
            row["market_cagr_3y"] = mkt["bench_cagr_3y"]
            if sector is not None:
                context = _market_context(m["cagr_3y"], mkt["bench_cagr_3y"], m["bench_cagr_3y"], own_label)
                if context:
                    reasons.append(context)
            elif _is_theme(detail.scheme_category):
                reasons.append("No index is available for this theme, so it is compared with the Nifty 500 "
                               "(the whole market)")
            row.update(m)
            row.update(signal=signal, reasons="; ".join(reasons), benchmark=own_label)
        if twin is not None:
            row.update(score=float(twin["composite_score"]),
                       category_rank=f"{int(twin['rank_in_category'])}/{int(twin['category_size'])}",
                       direct_twin_code=int(twin["scheme_code"]))
            alts = scores[(scores["category"] == twin["category"]) & (scores["scheme_code"] != twin["scheme_code"])]
            row["top_alternatives"] = "; ".join(
                f"{n} ({s:.0f})" for n, s in alts.nsmallest(3, "rank_in_category")[["scheme_name", "composite_score"]]
                .itertuples(index=False))
            if plan == "Regular":
                twin_detail = detail_fn(int(twin["scheme_code"]))
                if twin_detail is not None and not twin_detail.nav.empty:
                    gap = _same_window_gap(twin_detail.nav, nav, 3.0)
                    row["direct_extra_return"] = gap
                    row["est_annual_cost"] = value * max(gap, 0.0) if pd.notna(value) and pd.notna(gap) else np.nan
        rows.append(row)

    df = pd.DataFrame(rows)
    if df.empty:
        return PortfolioReview(df, unmatched, {"n_funds": 0, "n_unmatched": len(unmatched)})
    for col in ("score", "category_rank", "direct_extra_return", "est_annual_cost", "top_alternatives",
                "cagr_1y", "cagr_3y", "cagr_5y", "excess_3y", "roll3_latest_excess", "roll5_pct_beat",
                "downside_capture", "max_drawdown_5y", "current_drawdown", "trailing_4q", "benchmark",
                "excess_3y_market", "market_cagr_3y"):
        if col not in df.columns:
            df[col] = np.nan
    total = df["current_value"].sum(min_count=1)
    df["weight"] = df["current_value"] / total if pd.notna(total) and total else np.nan
    df["signal_order"] = df["signal"].map({s: i for i, s in enumerate(SIGNAL_ORDER)})
    df = df.sort_values(["signal_order", "current_value"], ascending=[True, False]).drop(columns="signal_order")

    invested = df["invested"].sum(min_count=1)
    regular = df[df["plan"] == "Regular"]
    summary = {
        "n_input_rows": int(len(raw)), "n_funds": int(len(df)), "n_unmatched": int(len(unmatched)),
        "total_value": float(total) if pd.notna(total) else np.nan,
        "total_invested": float(invested) if pd.notna(invested) else np.nan,
        "value_by_signal": df.groupby("signal")["current_value"].sum().reindex(SIGNAL_ORDER).dropna().to_dict(),
        "count_by_signal": df["signal"].value_counts().reindex(SIGNAL_ORDER).dropna().astype(int).to_dict(),
        "n_regular": int(len(regular)),
        "regular_value": float(regular["current_value"].sum()) if len(regular) else 0.0,
        "est_annual_cost_regular": float(df["est_annual_cost"].sum(min_count=1) or 0.0),
        "by_category": df.groupby("category")["current_value"].sum().sort_values(ascending=False).to_dict(),
        "by_amc": df.groupby("fund_house")["current_value"].sum().sort_values(ascending=False).to_dict(),
    }
    if pd.notna(summary["total_invested"]) and summary["total_invested"]:
        summary["gain_pct"] = summary["total_value"] / summary["total_invested"] - 1
    return PortfolioReview(df.reset_index(drop=True), unmatched.reset_index(drop=True), summary)


# --------------------------------------------------------------------------- #
# Data access helpers shared by CLI and dashboard
# --------------------------------------------------------------------------- #
def make_detail_fn(store: Store, client: MFApiClient | None = None,
                   fetch: DetailFn | None = None) -> DetailFn:
    """Scheme detail from the local store when available, else from mfapi (memoised).

    ``fetch`` overrides the remote lookup (the dashboard passes a cached one).
    """
    meta = store.read_meta()
    meta = meta.set_index("scheme_code") if not meta.empty else meta
    cache: dict[int, SchemeDetail | None] = {}
    client = client if (client or fetch) else MFApiClient()

    def fn(code: int) -> SchemeDetail | None:
        code = int(code)
        if code in cache:
            return cache[code]
        detail: SchemeDetail | None = None
        if not meta.empty and code in meta.index and store.nav_path(code).exists():
            r = meta.loc[code]
            detail = SchemeDetail(code, str(r["scheme_name"]), str(r["fund_house"]), str(r["scheme_type"]),
                                  str(r["scheme_category"]), r["isin_growth"], store.read_nav(code))
        elif fetch is not None:
            detail = fetch(code)
        else:
            try:
                detail = client.scheme_detail(code)
            except DataSourceError as exc:
                log.warning("Scheme %s unavailable: %s", code, exc)
        cache[code] = detail
        return detail

    return fn


def load_scheme_list(store: Store, client: MFApiClient | None = None) -> pd.DataFrame:
    schemes = store.read_all_schemes()
    if schemes.empty:
        schemes = (client or MFApiClient()).list_schemes()
    return schemes


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _fmt_pct(x: float) -> str:
    return "—" if pd.isna(x) else f"{x:+.1%}"


def write_report(review: PortfolioReview, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    s = review.summary
    summary_rows = [
        ("Funds reviewed", s.get("n_funds")), ("Rows not matched", s.get("n_unmatched")),
        ("Total current value", s.get("total_value")), ("Total invested", s.get("total_invested")),
        ("Regular-plan funds", s.get("n_regular")), ("Value in Regular plans", s.get("regular_value")),
        ("Est. extra cost/yr of Regular plans", s.get("est_annual_cost_regular")),
    ] + [(f"Value - {k}", v) for k, v in s.get("value_by_signal", {}).items()]
    with pd.ExcelWriter(path, engine="openpyxl") as xl:
        pd.DataFrame(summary_rows, columns=["Metric", "Value"]).to_excel(xl, sheet_name="Summary", index=False)
        h = review.holdings
        h.drop(columns=["quarter_checks"], errors="ignore").to_excel(xl, sheet_name="Holdings", index=False)
        if "quarter_checks" in h:
            q_rows = [{"fund": r.fund, "checked_on": q["date"], "fund_past_12m": q["fund_1y"],
                       "index_past_12m": q["bench_1y"], "gap_points": (q["fund_1y"] - q["bench_1y"]) * 100}
                      for r in h.itertuples(index=False) if isinstance(r.quarter_checks, list)
                      for q in r.quarter_checks]
            if q_rows:
                pd.DataFrame(q_rows).to_excel(xl, sheet_name="Quarter checks", index=False)
        if not review.unmatched.empty:
            review.unmatched.to_excel(xl, sheet_name="Not matched", index=False)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Review your mutual fund holdings against benchmarks and peers")
    p.add_argument("file", nargs="?", type=Path, help="Excel/CSV export of your holdings")
    p.add_argument("--out", type=Path, default=config.ROOT_DIR / "reports")
    p.add_argument("--template", action="store_true", help="write my_portfolio/holdings_template.csv")
    args = p.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # Windows consoles default to cp1252 (no ₹)
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    for noisy in ("urllib3",):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    if args.template:
        dest = config.ROOT_DIR / "my_portfolio" / "holdings_template.csv"
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes(template_csv())
        print(f"Template written to {dest}")
        return 0
    if not args.file:
        p.error("give a holdings file, or --template")

    store = Store()
    scores = store.read_scores()
    if scores.empty:
        log.warning("No scores found - run `python pipeline.py run` for category ranks.")
    raw = read_holdings(args.file.read_bytes(), args.file.name)
    log.info("Read %d holdings rows from %s", len(raw), args.file.name)
    client = MFApiClient()
    review = analyse_portfolio(raw, scores, load_scheme_list(store, client), make_detail_fn(store, client),
                               store.read_benchmark)

    s, h = review.summary, review.holdings
    print(f"\n{s['n_funds']} funds reviewed, {s['n_unmatched']} rows not matched.")
    for sig, n in s.get("count_by_signal", {}).items():
        print(f"  {sig:<16} {n:>3} funds  ₹{s['value_by_signal'].get(sig, 0):,.0f}")
    if s.get("n_regular"):
        print(f"  Regular plans: {s['n_regular']} funds, est. extra cost ≈ ₹{s['est_annual_cost_regular']:,.0f}/yr")
    print()
    for r in h.itertuples(index=False):
        print(f"[{r.signal}] {r.fund}  ({r.plan}, {r.category})  3Y vs bench: {_fmt_pct(r.excess_3y)}")
        if isinstance(r.reasons, str) and r.reasons:
            print(f"    {r.reasons}")
    if not review.unmatched.empty:
        print("\nNot matched (add an ISIN or Scheme Code column for these):")
        for name in review.unmatched["input_name"]:
            print(f"  - {name}")
    stem = re.sub(r"[^A-Za-z0-9]+", "_", args.file.stem).strip("_")[:40]
    out = args.out / f"portfolio_review_{stem}_{pd.Timestamp.now():%Y%m%d_%H%M%S}.xlsx"
    write_report(review, out)
    print(f"\nFull report: {out}")
    print("Signals are computed from past performance; they are not investment advice.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
