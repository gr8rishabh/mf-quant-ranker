from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from data_sources import SchemeDetail  # noqa: E402
from portfolio import (SchemeResolver, _token_subset, assess, base_name, option_of,  # noqa: E402
                       plan_of, read_holdings)

MESSY_CSV = """Holdings Statement,,,,
Generated on 28-11-2026,,,,
,,,,
Scheme Name,Units,Avg NAV,Invested Value,Current Value
Alpha Flexi Cap Fund Direct Growth,100.5,50.8,"₹1,50,000","2,45,000"
Beta Mid Cap Fund - Regular Plan - Growth,520,96.1,50000,"(1,000)"
Total,,,"2,00,000","2,44,000"
""".encode()


def test_read_holdings_finds_header_and_cleans_numbers():
    df = read_holdings(MESSY_CSV, "export.csv")
    assert list(df["input_name"]) == ["Alpha Flexi Cap Fund Direct Growth", "Beta Mid Cap Fund - Regular Plan - Growth"]
    assert df["invested"].tolist() == [150000.0, 50000.0]   # "Avg NAV" column is not taken as cost
    assert df["current_value"].tolist() == [245000.0, -1000.0]
    assert df["units"].iloc[0] == pytest.approx(100.5)


def test_read_holdings_rejects_files_without_names():
    with pytest.raises(ValueError):
        read_holdings(b"a,b\n1,2\n", "x.csv")


def test_name_helpers():
    assert plan_of("X Fund - Direct Plan - Growth") == "Direct"
    assert plan_of("X Fund Reg Gr") == "Regular"
    assert plan_of("X Fund - Growth") is None
    assert option_of("X Fund - IDCW Payout") == "IDCW"
    assert base_name("HDFC Mid-Cap Opportunities Fund - Direct Plan - Growth") == "hdfc mid cap opportunities"
    assert base_name("Axis Equity & Debt Fund") == "axis equity debt"


def test_token_subset_handles_renames_but_not_lookalikes():
    assert _token_subset("hdfc mid cap opportunities", "hdfc mid cap")
    assert _token_subset("icici prudential bluechip", "icici prudential large cap erstwhile bluechip")
    assert not _token_subset("icici prudential equity debt", "icici prudential psu equity")
    assert not _token_subset("hdfc", "hdfc top 100")


def _detail(code: int, name: str) -> SchemeDetail:
    idx = pd.bdate_range(end=pd.Timestamp.now().normalize(), periods=50)
    return SchemeDetail(code, name, "AMC", "Open Ended", "Equity Scheme - Mid Cap Fund", None,
                        pd.Series(np.linspace(10, 12, 50), index=idx))


@pytest.fixture()
def resolver() -> SchemeResolver:
    names = {
        1: "Beta Mid Cap Fund - Direct Plan - Growth",
        2: "Beta Mid Cap Fund - Regular Plan - Growth",
        3: "Beta Mid Cap Fund - Regular Plan - IDCW",
        4: "Beta PSU Equity Fund - Direct Plan - Growth",
        5: "Gamma Small Cap Fund - Growth",
        6: "Gamma Small Cap Fund - Direct Plan - Growth",
    }
    schemes = pd.DataFrame({"scheme_code": list(names), "scheme_name": list(names.values()),
                            "isin_growth": ["INF000A01011", None, None, None, None, None]})
    return SchemeResolver(schemes, lambda c: _detail(c, names[c]) if c in names else None)


def test_resolver_matches_plan_and_option(resolver):
    assert resolver.resolve("Beta Mid-Cap Fund Direct Growth").scheme_code == 1
    assert resolver.resolve("Beta Midcap Fund Regular Growth").scheme_code == 2
    assert resolver.resolve("Beta Mid Cap Fund Regular IDCW").scheme_code == 3


def test_resolver_isin_and_unstated_plan(resolver):
    r = resolver.resolve("anything", isin="INF000A01011")
    assert r.scheme_code == 1 and r.confidence == "high"
    unstated = resolver.resolve("Gamma Small Cap Fund Growth")
    assert unstated.scheme_code == 5 and unstated.confidence == "medium"   # AMFI: no "Direct" = Regular


def test_resolver_rejects_different_fund(resolver):
    assert resolver.resolve("Beta Equity & Debt Fund Direct Growth").scheme_code is None


def test_category_words_must_agree():
    assert not _token_subset("motilal oswal mid cap", "motilal oswal large mid cap")
    assert not _token_subset("axis small cap", "axis small cap index")


def _bare_detail(code: int, name: str, nav_end: float, idcw: bool = False) -> SchemeDetail:
    idx = pd.bdate_range(end=pd.Timestamp.now().normalize(), periods=50)
    return SchemeDetail(code, name, "Delta MF", "Open Ended", "Equity Scheme - Mid Cap Fund", None,
                        pd.Series(np.linspace(10, nav_end, 50), index=idx),
                        isin_div="INF000X01999" if idcw else None)


def test_bare_names_infer_plan_and_use_nav_tiebreak():
    details = {10: _bare_detail(10, "Delta Midcap Fund", 104.6), 11: _bare_detail(11, "Delta Midcap Fund", 47.3, True),
               12: _bare_detail(12, "Delta Midcap Fund", 121.1), 13: _bare_detail(13, "Delta Midcap Fund", 49.4, True)}
    schemes = pd.DataFrame({"scheme_code": list(details), "scheme_name": [d.scheme_name for d in details.values()]})
    r = SchemeResolver(schemes, details.get)
    reg = r.resolve("Delta Midcap Fund Reg Gr")
    assert reg.scheme_code == 10 and reg.plan == "Regular"          # lower-NAV growth code
    direct = r.resolve("Delta Midcap Fund Direct Growth")
    assert direct.scheme_code == 12 and direct.plan == "Direct"
    # Value / units from the file pins the exact code even without a plan word.
    pinned = r.resolve("Delta Midcap Fund", expected_nav=121.0)
    assert pinned.scheme_code == 12 and pinned.confidence == "high"


def test_assess_signals():
    good = {"history_years": 8, "trailing_4q": False, "roll3_latest_excess": 0.02, "roll5_pct_beat": 90,
            "current_drawdown": -0.05}
    rank_top = pd.Series({"rank_in_category": 2, "category_size": 20, "composite_score": 85, "category": "Mid Cap"})
    rank_bottom = pd.Series({"rank_in_category": 19, "category_size": 20, "composite_score": 10, "category": "Mid Cap"})
    assert assess(good, rank_top, "Nifty 500")[0] == "On track"
    bad = {**good, "trailing_4q": True, "roll3_latest_excess": -0.03, "roll5_pct_beat": 30}
    signal, reasons = assess(bad, rank_bottom, "Nifty 500")
    assert signal == "Underperforming" and any("bottom quarter" in r for r in reasons)
    assert assess({**good, "roll3_latest_excess": -0.01}, rank_top, "Nifty 500")[0] == "Watch"
    assert assess({"history_years": 1.5}, None, "Nifty 500")[0] == "Too new"


def test_sector_benchmark_mapping():
    from portfolio import sector_benchmark
    theme = "Equity Scheme - Sectoral/ Thematic"
    assert sector_benchmark("Tata Digital India Fund - Regular Plan - Growth", theme)[1] == "Nifty IT"
    assert sector_benchmark("HDFC Banking & Financial Services Fund", theme)[1] == "Nifty Financial Services"
    assert sector_benchmark("Bank of India Consumption Fund", theme)[1] == "Nifty India Consumption"  # AMC name
    assert sector_benchmark("Bank of India Manufacturing & Infrastructure Fund", theme) is None       # blended
    assert sector_benchmark("UTI Transportation and Logistics Fund", theme) is None                   # no index
    assert sector_benchmark("HDFC Technology Fund", "Equity Scheme - Mid Cap Fund") is None           # not sectoral


def test_market_context_explains_where_the_gap_comes_from():
    from portfolio import _market_context
    sector_problem = _market_context(0.042, 0.107, 0.007, "Nifty IT")
    assert "comes from the sector, not the fund manager" in sector_problem
    assert "4.2% vs 10.7%" in sector_problem
    assert "paid off" in _market_context(0.15, 0.107, 0.12, "Nifty Bank")
    assert "trailed both" in _market_context(0.05, 0.107, 0.08, "Nifty Pharma")
