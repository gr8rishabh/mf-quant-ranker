"""Central configuration for the MF tracker.

Everything tunable lives here so the pipeline, scoring engine, alerts and
dashboard all agree on the same constants. Selected values can be overridden
through environment variables (useful in CI).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #
ROOT_DIR: Path = Path(__file__).resolve().parent
DATA_DIR: Path = Path(os.getenv("MF_DATA_DIR", ROOT_DIR / "data"))
NAV_DIR: Path = DATA_DIR / "nav"
BENCHMARK_DIR: Path = DATA_DIR / "benchmarks"
META_DIR: Path = DATA_DIR / "meta"
PROCESSED_DIR: Path = DATA_DIR / "processed"
WATCHLIST_FILE: Path = ROOT_DIR / "watchlist.txt"

IST = ZoneInfo("Asia/Kolkata")

# --------------------------------------------------------------------------- #
# Data sources
# --------------------------------------------------------------------------- #
MFAPI_BASE_URL: str = os.getenv("MFAPI_BASE_URL", "https://api.mfapi.in")

# Nightly data bundle published by GitHub Actions (used by hosted deployments,
# e.g. Streamlit Community Cloud). Format:
#   https://github.com/<user>/<repo>/releases/download/data-latest/mf-data.zip
# Can also be set as the DATA_BUNDLE_URL env var or Streamlit secret.
DATA_BUNDLE_URL: str = os.getenv(
    "DATA_BUNDLE_URL",
    "https://github.com/gr8rishabh/mf-quant-ranker/releases/download/data-latest/mf-data.zip",
)
DATA_BUNDLE_MAX_AGE_HOURS: float = 6.0
HTTP_TIMEOUT_SECONDS: float = 30.0
HTTP_MAX_RETRIES: int = 5
HTTP_BACKOFF_FACTOR: float = 1.0
# Global request ceiling shared by all worker threads (requests / second).
MFAPI_MAX_RPS: float = float(os.getenv("MFAPI_MAX_RPS", "4"))
DEFAULT_WORKERS: int = int(os.getenv("MF_WORKERS", "6"))

# Re-fetch a scheme's NAV only if the cached copy is older than this.
NAV_MAX_AGE_HOURS: float = float(os.getenv("MF_NAV_MAX_AGE_HOURS", "12"))
# Re-check the category of schemes we previously classified as out-of-scope.
META_TTL_DAYS: int = 30
# A scheme whose last NAV is older than this is treated as merged / wound up.
INACTIVE_AFTER_DAYS: int = 21

# SEBI category (as reported by AMFI / mfapi "scheme_category") -> short label.
# Matching is done on the part after "Equity Scheme - ", case-insensitively.
SEBI_CATEGORY_MAP: dict[str, str] = {
    "large cap fund": "Large Cap",
    "large & mid cap fund": "Large & Mid Cap",
    "flexi cap fund": "Flexi Cap",
    "multi cap fund": "Multi Cap",
    "mid cap fund": "Mid Cap",
    "small cap fund": "Small Cap",
    # SEBI lets an AMC run a Value OR a Contra fund, so they are ranked together.
    "value fund": "Value/Contra",
    "contra fund": "Value/Contra",
    "focused fund": "Focused",
    "elss": "ELSS",
    "elss fund": "ELSS",
}
TARGET_CATEGORIES: tuple[str, ...] = tuple(dict.fromkeys(SEBI_CATEGORY_MAP.values()))

# Name fragments that can never be a Direct-Growth active equity scheme in our
# universe. Used only to avoid needless detail requests; the authoritative
# filter is always the scheme_category returned by the API.
NAME_EXCLUDE_TOKENS: tuple[str, ...] = (
    "idcw", "dividend", "bonus", "payout", "reinvest", "segregated",
    "liquid", "overnight", "money market", "gilt", "debt", "bond",
    "duration", "credit risk", "banking and psu", "banking & psu",
    "corporate", "floater", "fixed maturity", "fmp", "interval",
    "arbitrage", "hybrid", "balanced advantage", "equity savings",
    "etf", "fund of fund", "fof", "index fund", "nifty", "sensex",
    "retirement", "children", "gold", "silver",
)

# Yahoo Finance benchmark symbols. NOTE: these are *price* indices, not TRI;
# see README for the implication (funds look ~1-1.5% p.a. better than vs TRI).
BENCHMARK_SYMBOLS: dict[str, str] = {
    "Large Cap": os.getenv("MF_BENCH_LARGE", "^NSEI"),      # Nifty 50
    "Flexi Cap": os.getenv("MF_BENCH_FLEXI", "^CRSLDX"),    # Nifty 500
    "Mid Cap": os.getenv("MF_BENCH_MID", "^CRSLDX"),
    "Small Cap": os.getenv("MF_BENCH_SMALL", "^CRSLDX"),
    # Yahoo has no reliable history for LargeMidcap 250 / Multicap 50:25:25, so the
    # broad Nifty 500 is used; ranking within each category is unaffected.
    "Large & Mid Cap": os.getenv("MF_BENCH_LARGEMID", "^CRSLDX"),
    "Multi Cap": os.getenv("MF_BENCH_MULTI", "^CRSLDX"),
    "Value/Contra": "^CRSLDX",
    "Focused": "^CRSLDX",
    "ELSS": "^CRSLDX",
}
FALLBACK_BENCHMARK: str = "^NSEI"
MARKET_BENCHMARK: str = "^CRSLDX"   # "the whole market" for every comparison

# Sector indices for sectoral/thematic funds: (regex on the normalised fund name,
# Yahoo symbol, label). First match wins. Themes with no Yahoo history
# (manufacturing, transport, defence, rural, business cycle, ESG...) stay on the
# Nifty 500. Sector funds are judged against their sector (manager skill) and
# separately shown against the Nifty 500 (was the sector bet worth it?).
SECTOR_BENCHMARKS: list[tuple[str, str, str]] = [
    (r"\b(technology|tech|digital|it)\b", "^CNXIT", "Nifty IT"),
    (r"\bpsu bank", "^CNXPSUBANK", "Nifty PSU Bank"),
    (r"\b(financial|finance|fin)\b", "NIFTY_FIN_SERVICE.NS", "Nifty Financial Services"),
    (r"\bbank(ing|s)?\b", "^NSEBANK", "Nifty Bank"),
    (r"\b(pharma|healthcare|health)\b", "^CNXPHARMA", "Nifty Pharma"),
    (r"\b(infrastructure|infra|build india)\b", "^CNXINFRA", "Nifty Infrastructure"),
    (r"\bfmcg\b", "^CNXFMCG", "Nifty FMCG"),
    (r"\b(consumption|consumer)\b", "^CNXCONSUM", "Nifty India Consumption"),
    (r"\b(auto|automotive)\b", "^CNXAUTO", "Nifty Auto"),
    (r"\b(energy|power|oil)\b", "^CNXENERGY", "Nifty Energy"),
    (r"\b(psu|pse|public sector)\b", "^CNXPSE", "Nifty PSE"),
    (r"\bmnc\b", "^CNXMNC", "Nifty MNC"),
    (r"\b(realty|real estate|housing)\b", "^CNXREALTY", "Nifty Realty"),
    (r"\bmetals?\b", "^CNXMETAL", "Nifty Metal"),
]
BENCHMARK_LABELS: dict[str, str] = {"^NSEI": "Nifty 50", "^CRSLDX": "Nifty 500",
                                    **{sym: label for _, sym, label in SECTOR_BENCHMARKS}}


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ScoringConfig:
    risk_free_rate: float = 0.065
    min_history_years: float = 5.0
    lookback_years: float = 5.0          # window for Sortino, capture, MDD
    trading_days: int = 252
    min_capture_months: int = 6          # minimum benchmark-down months

    # Top-level weights (must sum to 1).
    w_consistency_5y: float = 0.40
    w_downside: float = 0.30
    w_sortino: float = 0.20
    w_momentum_3y: float = 0.10

    # Sub-weights inside each block.
    consistency_sub: dict[str, float] = field(default_factory=lambda: {
        "roll5_pct_beat": 0.50,       # % of 5Y windows beating benchmark
        "roll5_median_excess": 0.30,  # typical 5Y outperformance
        "roll5_min": 0.20,            # worst-case 5Y CAGR
    })
    downside_sub: dict[str, float] = field(default_factory=lambda: {
        "downside_capture": 0.50,     # lower is better
        "max_drawdown_5y": 0.50,      # less negative is better
    })
    momentum_sub: dict[str, float] = field(default_factory=lambda: {
        "roll3_excess_trailing_1y": 0.60,  # avg 3Y excess over last 12 months
        "roll3_latest_excess": 0.40,       # latest 3Y excess
    })

    def __post_init__(self) -> None:
        total = self.w_consistency_5y + self.w_downside + self.w_sortino + self.w_momentum_3y
        if abs(total - 1.0) > 1e-9:
            raise ValueError(f"Top-level weights must sum to 1, got {total}")
        for name, sub in (("consistency", self.consistency_sub),
                          ("downside", self.downside_sub),
                          ("momentum", self.momentum_sub)):
            if abs(sum(sub.values()) - 1.0) > 1e-9:
                raise ValueError(f"{name} sub-weights must sum to 1")


SCORING = ScoringConfig()

# --------------------------------------------------------------------------- #
# Alerts
# --------------------------------------------------------------------------- #
ALERT_DRAWDOWN_THRESHOLD: float = 0.25
ALERT_UNDERPERF_QUARTERS: int = 4
ALERT_DEFAULT_TOP_N: int = 5   # per category, when no watchlist exists


def ensure_dirs() -> None:
    for d in (DATA_DIR, NAV_DIR, BENCHMARK_DIR, META_DIR, PROCESSED_DIR):
        d.mkdir(parents=True, exist_ok=True)
