"""Remote data access: mfapi.in (scheme list + NAV history) and Yahoo Finance
(benchmark indices).

* All HTTP goes through one ``requests.Session`` with urllib3 retries
  (exponential back-off, honours ``Retry-After``) and a thread-safe global
  rate limiter, so many worker threads can share it safely.
* Raw API payloads are converted into clean, typed pandas objects here; nothing
  downstream needs to know about mfapi's string formats.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import config

log = logging.getLogger(__name__)


class DataSourceError(RuntimeError):
    """Raised when a remote source returns unusable data."""


# --------------------------------------------------------------------------- #
# Rate limiting
# --------------------------------------------------------------------------- #
class RateLimiter:
    """Minimal thread-safe limiter enforcing a minimum interval between calls."""

    def __init__(self, max_per_second: float) -> None:
        if max_per_second <= 0:
            raise ValueError("max_per_second must be positive")
        self._interval = 1.0 / max_per_second
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = self._next_allowed - now
            self._next_allowed = max(now, self._next_allowed) + self._interval
        if delay > 0:
            time.sleep(delay)


def build_session(max_retries: int = config.HTTP_MAX_RETRIES,
                  backoff: float = config.HTTP_BACKOFF_FACTOR,
                  pool_size: int = 32) -> requests.Session:
    retry = Retry(
        total=max_retries,
        connect=max_retries,
        read=max_retries,
        status=max_retries,
        backoff_factor=backoff,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=pool_size, pool_maxsize=pool_size)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": "mf-quant-tracker/1.0", "Accept": "application/json"})
    return session


# --------------------------------------------------------------------------- #
# NAV cleaning
# --------------------------------------------------------------------------- #
def clean_nav_series(raw: pd.Series, spike_threshold: float = 0.20) -> pd.Series:
    """Return a sorted, de-duplicated, strictly positive NAV series.

    Also removes isolated one-day spikes (a jump of more than ``spike_threshold``
    that fully reverses the next day) which are almost always data-entry errors
    in AMFI feeds rather than genuine market moves.
    """
    s = pd.to_numeric(raw, errors="coerce")
    s.index = pd.to_datetime(s.index)
    s = s[np.isfinite(s) & (s > 0)]
    s = s[~s.index.duplicated(keep="last")].sort_index()
    if len(s) < 3:
        return s.astype("float64")

    for _ in range(3):  # a few passes in case spikes are adjacent
        r = s.pct_change()
        r_next = r.shift(-1)
        spike = (r.abs() > spike_threshold) & (r_next.abs() > spike_threshold * 0.8) & (np.sign(r) != np.sign(r_next))
        if not spike.any():
            break
        log.debug("Dropping %d NAV spike(s)", int(spike.sum()))
        s = s[~spike]
    s.name = "nav"
    return s.astype("float64")


# --------------------------------------------------------------------------- #
# mfapi.in
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SchemeDetail:
    scheme_code: int
    scheme_name: str
    fund_house: str
    scheme_type: str
    scheme_category: str
    isin_growth: str | None
    nav: pd.Series
    # Set for IDCW options. mfapi lists some schemes under a bare name (no
    # "Direct"/"Regular"/"IDCW"), so this is the only reliable option marker.
    isin_div: str | None = None


class MFApiClient:
    def __init__(self, base_url: str = config.MFAPI_BASE_URL,
                 max_rps: float = config.MFAPI_MAX_RPS,
                 timeout: float = config.HTTP_TIMEOUT_SECONDS,
                 session: requests.Session | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = session or build_session()
        self.limiter = RateLimiter(max_rps)

    def _get_json(self, path: str) -> Any:
        url = f"{self.base_url}{path}"
        self.limiter.wait()
        try:
            resp = self.session.get(url, timeout=self.timeout)
        except requests.RequestException as exc:
            raise DataSourceError(f"GET {url} failed: {exc}") from exc
        if resp.status_code != 200:
            raise DataSourceError(f"GET {url} -> HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as exc:
            raise DataSourceError(f"GET {url} returned invalid JSON") from exc

    def list_schemes(self) -> pd.DataFrame:
        """All schemes known to mfapi: columns scheme_code, scheme_name, isin_growth."""
        payload = self._get_json("/mf")
        if not isinstance(payload, list) or not payload:
            raise DataSourceError("Empty scheme list from mfapi")
        df = pd.DataFrame(payload).rename(columns={
            "schemeCode": "scheme_code", "schemeName": "scheme_name", "isinGrowth": "isin_growth",
            "isinDivReinvestment": "isin_div",
        })
        df["scheme_code"] = pd.to_numeric(df["scheme_code"], errors="coerce")
        df = df.dropna(subset=["scheme_code", "scheme_name"])
        df["scheme_code"] = df["scheme_code"].astype("int64")
        cols = [c for c in ("scheme_code", "scheme_name", "isin_growth", "isin_div") if c in df.columns]
        return df[cols].drop_duplicates("scheme_code").reset_index(drop=True)

    def scheme_detail(self, scheme_code: int) -> SchemeDetail:
        payload = self._get_json(f"/mf/{int(scheme_code)}")
        meta = payload.get("meta") or {}
        data = payload.get("data") or []
        if not meta:
            raise DataSourceError(f"No metadata for scheme {scheme_code}")
        if data:
            frame = pd.DataFrame(data)
            idx = pd.to_datetime(frame["date"], format="%d-%m-%Y", errors="coerce")
            raw = pd.Series(frame["nav"].values, index=idx)
            raw = raw[raw.index.notna()]
            nav = clean_nav_series(raw)
        else:
            nav = pd.Series(dtype="float64", name="nav")
        return SchemeDetail(
            scheme_code=int(meta.get("scheme_code", scheme_code)),
            scheme_name=str(meta.get("scheme_name", "")).strip(),
            fund_house=str(meta.get("fund_house", "")).strip(),
            scheme_type=str(meta.get("scheme_type", "")).strip(),
            scheme_category=str(meta.get("scheme_category", "")).strip(),
            isin_growth=meta.get("isin_growth"),
            nav=nav,
            isin_div=meta.get("isin_div_reinvestment"),
        )


# --------------------------------------------------------------------------- #
# Universe filters
# --------------------------------------------------------------------------- #
def is_direct_growth_candidate(name: str) -> bool:
    """Cheap name-based pre-filter for Direct Plan - Growth active equity schemes.

    Bare names without any plan word (e.g. "Motilal Oswal Midcap Fund") are
    kept too: mfapi lists several large funds that way, and their plan is
    inferred later from sibling NAVs (see ``pipeline.assign_plans``).
    """
    n = " ".join(str(name).lower().replace("-", " ").split())
    if any(tok in n for tok in config.NAME_EXCLUDE_TOKENS):
        return False
    if "direct" in n:
        return "growth" in n
    return "regular" not in n


def explicit_plan(name: str) -> str | None:
    tokens = set(re.sub(r"[^a-z]+", " ", str(name).lower()).split())
    if "direct" in tokens:
        return "Direct"
    if "regular" in tokens:
        return "Regular"
    return None


def classify_category(scheme_category: str) -> str | None:
    """Map AMFI's 'Equity Scheme - Large Cap Fund' style string to our label."""
    raw = str(scheme_category or "").strip().lower()
    if not raw.startswith("equity scheme"):
        return None
    _, _, sub = raw.partition("-")
    sub = " ".join(sub.split()).replace(" and ", " & ")
    return config.SEBI_CATEGORY_MAP.get(sub)


# --------------------------------------------------------------------------- #
# Benchmarks (Yahoo Finance)
# --------------------------------------------------------------------------- #
def fetch_benchmark(symbol: str, retries: int = 4, backoff: float = 2.0) -> pd.Series:
    """Full daily close history for a Yahoo Finance index symbol."""
    import yfinance as yf  # imported lazily: heavy, and not needed by the dashboard

    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            hist = yf.Ticker(symbol).history(period="max", auto_adjust=False, actions=False)
            if hist is None or hist.empty or "Close" not in hist:
                raise DataSourceError(f"No data returned for {symbol}")
            close = hist["Close"].copy()
            idx = pd.DatetimeIndex(close.index)
            if idx.tz is not None:
                idx = idx.tz_convert(config.IST).tz_localize(None)
            close.index = idx.normalize()
            series = clean_nav_series(close, spike_threshold=0.15)
            series.name = symbol
            log.info("Benchmark %s: %d rows %s -> %s", symbol, len(series),
                     series.index.min().date(), series.index.max().date())
            return series
        except Exception as exc:  # yfinance raises a zoo of exception types
            last_exc = exc
            wait = backoff ** attempt
            log.warning("Benchmark %s attempt %d/%d failed: %s (retrying in %.0fs)",
                        symbol, attempt, retries, exc, wait)
            time.sleep(wait)
    raise DataSourceError(f"Could not fetch benchmark {symbol}: {last_exc}")
