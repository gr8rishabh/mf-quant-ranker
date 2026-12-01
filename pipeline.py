"""Ingestion + scoring pipeline.

Usage::

    python pipeline.py ingest          # refresh scheme metadata, NAVs, benchmarks
    python pipeline.py score           # recompute metrics + composite scores
    python pipeline.py run             # ingest then score (what CI runs daily)

Repeated runs are fast: schemes already classified as out-of-scope are not
re-requested for ``META_TTL_DAYS``, and NAVs fetched within
``NAV_MAX_AGE_HOURS`` are reused unless ``--force`` is given.
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Iterable

import pandas as pd

import config
import numpy as np

from data_sources import (DataSourceError, MFApiClient, classify_category, explicit_plan,
                          fetch_benchmark, is_direct_growth_candidate)
from metrics import composite_scores, compute_fund_metrics, history_years
from storage import Store

log = logging.getLogger("pipeline")


def _now_ist() -> pd.Timestamp:
    return pd.Timestamp.now(tz=config.IST).tz_localize(None)


# --------------------------------------------------------------------------- #
# Ingestion
# --------------------------------------------------------------------------- #
def _needs_fetch(row: pd.Series | None, store: Store, now: pd.Timestamp,
                 targets: set[str], force: bool) -> bool:
    if row is None:
        return True
    category = row.get("category")
    checked = row.get("meta_checked_at")
    if pd.isna(category) or category not in targets:
        # Became in scope because the category list was widened: fetch it now.
        if classify_category(str(row.get("scheme_category") or "")) in targets:
            return True
        # Out-of-scope scheme: re-check its category only occasionally.
        return pd.isna(checked) or (now - pd.Timestamp(checked)).days >= config.META_TTL_DAYS
    if force or not store.nav_path(int(row["scheme_code"])).exists():
        return True
    fetched = row.get("nav_fetched_at")
    if pd.isna(fetched):
        return True
    return (now - pd.Timestamp(fetched)).total_seconds() / 3600 >= config.NAV_MAX_AGE_HOURS


def _fetch_one(client: MFApiClient, store: Store, code: int, targets: set[str],
               now: pd.Timestamp) -> dict[str, Any]:
    detail = client.scheme_detail(code)
    category = classify_category(detail.scheme_category)
    in_scope = category in targets
    nav = detail.nav
    record: dict[str, Any] = {
        "scheme_code": code,
        "scheme_name": detail.scheme_name,
        "fund_house": detail.fund_house,
        "scheme_type": detail.scheme_type,
        "scheme_category": detail.scheme_category,
        "category": category if in_scope else None,
        "isin_growth": detail.isin_growth,
        "isin_div": detail.isin_div,
        "latest_nav": float(nav.iloc[-1]) if not nav.empty else None,
        "first_date": nav.index.min() if not nav.empty else pd.NaT,
        "last_date": nav.index.max() if not nav.empty else pd.NaT,
        "n_obs": int(len(nav)),
        "history_years": history_years(nav),
        "is_active": bool(not nav.empty and (now - nav.index.max()).days <= config.INACTIVE_AFTER_DAYS),
        "nav_fetched_at": now if in_scope else pd.NaT,
        "meta_checked_at": now,
    }
    if in_scope and not nav.empty:
        store.write_nav(code, nav)
    return record


def ingest_navs(store: Store, client: MFApiClient, workers: int = config.DEFAULT_WORKERS,
                force: bool = False, limit: int | None = None,
                categories: Iterable[str] = config.TARGET_CATEGORIES) -> pd.DataFrame:
    targets = set(categories)
    now = _now_ist()
    schemes = client.list_schemes()
    store.write_all_schemes(schemes)  # used by the portfolio review to match any fund/plan
    candidates = schemes[schemes["scheme_name"].map(is_direct_growth_candidate)]
    log.info("mfapi lists %d schemes; %d pass the Direct-Growth name filter", len(schemes), len(candidates))

    meta = store.read_meta()
    meta_idx = meta.set_index("scheme_code", drop=False) if not meta.empty else pd.DataFrame()
    todo: list[int] = []
    for code in candidates["scheme_code"].astype(int):
        row = meta_idx.loc[code] if (not meta_idx.empty and code in meta_idx.index) else None
        if _needs_fetch(row, store, now, targets, force):
            todo.append(code)
    if limit:
        todo = todo[:limit]
    log.info("Fetching details for %d schemes (%d cached)", len(todo), len(candidates) - len(todo))

    records: list[dict[str, Any]] = []
    failures: list[int] = []
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(_fetch_one, client, store, code, targets, now): code for code in todo}
        for i, fut in enumerate(as_completed(futures), start=1):
            code = futures[fut]
            try:
                records.append(fut.result())
            except (DataSourceError, ValueError, KeyError) as exc:
                failures.append(code)
                log.warning("Scheme %s failed: %s", code, exc)
            if i % 100 == 0 or i == len(futures):
                log.info("  %d/%d done (%.0fs)", i, len(futures), time.monotonic() - started)

    if failures:
        # Second, slow sequential pass: most failures are transient 429s.
        log.info("Retrying %d failed schemes sequentially after a cool-down", len(failures))
        time.sleep(30)
        still_failed: list[int] = []
        for code in failures:
            time.sleep(1.0)
            try:
                records.append(_fetch_one(client, store, code, targets, now))
            except (DataSourceError, ValueError, KeyError) as exc:
                still_failed.append(code)
                log.warning("Scheme %s failed again: %s", code, exc)
        failures = still_failed

    if records:
        new = pd.DataFrame(records)
        merged = pd.concat([meta, new], ignore_index=True) if not meta.empty else new
        merged = merged.drop_duplicates("scheme_code", keep="last").reset_index(drop=True)
        merged["plan"] = assign_plans(merged)
        store.write_meta(merged)
    meta = store.read_meta()
    in_scope = meta[meta["category"].isin(targets)]
    log.info("Universe: %d in-scope schemes (%d active). %d failures.",
             len(in_scope), int(in_scope["is_active"].fillna(False).astype(bool).sum()), len(failures))
    if failures and len(failures) == len(todo) and todo:
        raise DataSourceError("Every scheme request failed - is mfapi.in reachable?")
    return meta


def assign_plans(meta: pd.DataFrame) -> pd.Series:
    """Direct / Regular for every scheme; None where it can't be determined.

    Explicit names win. For bare names (no plan word), the two active Growth
    codes sharing an identical name and AMC are the Direct and Regular plans,
    and Direct always has the higher NAV (lower expenses compound, and both
    plans started from the same NAV). IDCW codes are recognised by their
    dividend ISIN. Groups that don't reduce to exactly two codes stay None.
    """
    plan = meta["scheme_name"].map(explicit_plan).astype(object)
    isin_div = meta["isin_div"] if "isin_div" in meta else pd.Series(pd.NA, index=meta.index)
    latest = pd.to_numeric(meta.get("latest_nav"), errors="coerce") if "latest_nav" in meta \
        else pd.Series(np.nan, index=meta.index)
    bare = (plan.isna() & isin_div.isna() & latest.notna()
            & meta["is_active"].fillna(False).astype(bool))
    key = (meta["scheme_name"].fillna("").str.lower().str.replace(r"[^a-z0-9]+", " ", regex=True).str.strip()
           + "|" + meta["fund_house"].fillna("").str.lower())
    for _, grp in latest[bare].groupby(key[bare]):
        if len(grp) == 2:
            plan[grp.index] = "Regular"
            plan[grp.idxmax()] = "Direct"
    return plan


def refresh_benchmarks(store: Store) -> dict[str, pd.Series]:
    symbols = sorted(set(config.BENCHMARK_SYMBOLS.values()) | {config.FALLBACK_BENCHMARK}
                     | {sym for _, sym, _ in config.SECTOR_BENCHMARKS})
    out: dict[str, pd.Series] = {}
    for sym in symbols:
        try:
            series = fetch_benchmark(sym)
            store.write_benchmark(sym, series)
            out[sym] = series
        except DataSourceError as exc:
            cached = store.read_benchmark(sym)
            if cached.empty:
                log.error("Benchmark %s unavailable and no cache: %s", sym, exc)
            else:
                log.warning("Benchmark %s refresh failed, using cache to %s", sym, cached.index.max().date())
                out[sym] = cached
    return out


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #
def _pick_benchmark(category: str, nav: pd.Series, benches: dict[str, pd.Series]) -> tuple[str, pd.Series]:
    """Category benchmark if it covers the fund's history, else the fallback."""
    preferred = config.BENCHMARK_SYMBOLS.get(category, config.FALLBACK_BENCHMARK)
    need_start = max(nav.index[0], nav.index[-1] - pd.DateOffset(years=10))
    for sym in (preferred, config.FALLBACK_BENCHMARK):
        b = benches.get(sym)
        if b is not None and not b.empty and b.index[0] <= need_start + pd.Timedelta(days=30) \
                and b.index[-1] >= nav.index[-1] - pd.Timedelta(days=10):
            return sym, b
    raise DataSourceError(f"No benchmark covers {category} fund history")


def score_universe(store: Store, cfg: config.ScoringConfig = config.SCORING) -> pd.DataFrame:
    meta = store.read_meta()
    universe = meta[meta["category"].isin(config.TARGET_CATEGORIES)
                    & meta["is_active"].fillna(False).astype(bool)
                    & (assign_plans(meta) == "Direct")]
    if universe.empty:
        raise RuntimeError("No in-scope schemes found. Run `python pipeline.py ingest` first.")
    symbols = set(config.BENCHMARK_SYMBOLS.values()) | {config.FALLBACK_BENCHMARK}
    benches = {s: store.read_benchmark(s) for s in symbols}
    benches = {s: b for s, b in benches.items() if not b.empty}
    if not benches:
        raise RuntimeError("No benchmark data cached. Run `python pipeline.py ingest` first.")

    navs = store.read_navs(universe["scheme_code"])
    rows: list[dict[str, Any]] = []
    skipped_short = 0
    for rec in universe.itertuples(index=False):
        nav = navs.get(int(rec.scheme_code))
        if nav is None or nav.empty:
            continue
        try:
            sym, bench = _pick_benchmark(rec.category, nav, benches)
            m = compute_fund_metrics(nav, bench, cfg)
        except (DataSourceError, ValueError, ZeroDivisionError) as exc:
            log.warning("Scoring failed for %s (%s): %s", rec.scheme_code, rec.scheme_name, exc)
            continue
        if m is None:
            skipped_short += 1
            continue
        rows.append({
            "scheme_code": int(rec.scheme_code), "scheme_name": rec.scheme_name,
            "fund_house": rec.fund_house, "category": rec.category,
            "benchmark": sym, "benchmark_name": config.BENCHMARK_LABELS.get(sym, sym), **m,
        })
    log.info("Scored %d funds; %d skipped for < %.0f years history",
             len(rows), skipped_short, cfg.min_history_years)
    if not rows:
        raise RuntimeError("No fund met the minimum history requirement.")
    scores = composite_scores(pd.DataFrame(rows), cfg)
    scores["computed_at"] = _now_ist()
    store.write_scores(scores)
    for cat, grp in scores.groupby("category"):
        top = grp.nsmallest(3, "rank_in_category")
        log.info("%s top 3: %s", cat, "; ".join(f"{r.scheme_name} ({r.composite_score:.1f})"
                                                for r in top.itertuples()))
    return scores


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    for noisy in ("urllib3", "yfinance", "peewee"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Indian Direct-Growth MF ingestion & scoring")
    parser.add_argument("command", choices=("ingest", "score", "run"))
    parser.add_argument("--workers", type=int, default=config.DEFAULT_WORKERS)
    parser.add_argument("--force", action="store_true", help="re-download NAVs even if fresh")
    parser.add_argument("--limit", type=int, default=None, help="cap scheme detail requests (testing)")
    parser.add_argument("--categories", nargs="+", default=list(config.TARGET_CATEGORIES),
                        choices=list(config.TARGET_CATEGORIES))
    parser.add_argument("--skip-benchmarks", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    config.ensure_dirs()
    store = Store()

    try:
        if args.command in ("ingest", "run"):
            ingest_navs(store, MFApiClient(), workers=args.workers, force=args.force,
                        limit=args.limit, categories=args.categories)
            if not args.skip_benchmarks:
                refresh_benchmarks(store)
        if args.command in ("score", "run"):
            score_universe(store)
    except (DataSourceError, RuntimeError) as exc:
        log.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
