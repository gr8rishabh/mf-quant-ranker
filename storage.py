"""Local storage: one Parquet file per scheme / benchmark, queried via DuckDB.

Layout::

    data/
      nav/<scheme_code>.parquet        (scheme_code, date, nav)
      benchmarks/<symbol>.parquet      (symbol, date, close)
      meta/schemes.parquet             scheme metadata + fetch bookkeeping
      processed/scores.parquet|csv     scoring output
      processed/alerts.csv             latest red-flag scan

Writes are atomic (temp file + ``os.replace``) so a crashed run or a reader
running concurrently (the dashboard) never sees a half-written file.
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Iterable

import duckdb
import pandas as pd

import config

log = logging.getLogger(__name__)

META_COLUMNS: list[str] = [
    "scheme_code", "scheme_name", "fund_house", "scheme_type", "scheme_category",
    "category", "isin_growth", "isin_div", "plan", "latest_nav", "first_date", "last_date", "n_obs",
    "history_years", "is_active", "nav_fetched_at", "meta_checked_at",
]


def _atomic_write_parquet(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    os.close(fd)
    try:
        df.to_parquet(tmp, index=False, engine="pyarrow", compression="zstd")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _symbol_to_filename(symbol: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", symbol) + ".parquet"


class Store:
    def __init__(self, data_dir: Path = config.DATA_DIR) -> None:
        self.data_dir = Path(data_dir)
        self.nav_dir = self.data_dir / "nav"
        self.bench_dir = self.data_dir / "benchmarks"
        self.meta_path = self.data_dir / "meta" / "schemes.parquet"
        self.processed_dir = self.data_dir / "processed"
        self.scores_path = self.processed_dir / "scores.parquet"
        self.alerts_path = self.processed_dir / "alerts.csv"
        for d in (self.nav_dir, self.bench_dir, self.meta_path.parent, self.processed_dir):
            d.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ NAV --
    def nav_path(self, scheme_code: int) -> Path:
        return self.nav_dir / f"{int(scheme_code)}.parquet"

    def write_nav(self, scheme_code: int, nav: pd.Series) -> None:
        df = pd.DataFrame({
            "scheme_code": pd.Series(int(scheme_code), index=nav.index, dtype="int64"),
            "date": pd.DatetimeIndex(nav.index).astype("datetime64[ns]"),
            "nav": nav.astype("float64").values,
        })
        _atomic_write_parquet(df, self.nav_path(scheme_code))

    def read_nav(self, scheme_code: int) -> pd.Series:
        path = self.nav_path(scheme_code)
        if not path.exists():
            return pd.Series(dtype="float64", name="nav")
        df = pd.read_parquet(path, columns=["date", "nav"])
        s = pd.Series(df["nav"].values, index=pd.DatetimeIndex(df["date"]), name="nav")
        return s.sort_index()

    def read_navs(self, scheme_codes: Iterable[int]) -> dict[int, pd.Series]:
        """Load several schemes in one DuckDB scan."""
        codes = sorted({int(c) for c in scheme_codes})
        files = [self.nav_path(c).as_posix() for c in codes if self.nav_path(c).exists()]
        if not files:
            return {}
        with duckdb.connect() as con:
            df = con.execute(
                "SELECT scheme_code, date, nav FROM read_parquet(?) ORDER BY scheme_code, date",
                [files],
            ).df()
        out: dict[int, pd.Series] = {}
        for code, grp in df.groupby("scheme_code", sort=False):
            out[int(code)] = pd.Series(grp["nav"].values, index=pd.DatetimeIndex(grp["date"]), name="nav")
        return out

    # ----------------------------------------------------------- benchmarks --
    def write_benchmark(self, symbol: str, series: pd.Series) -> None:
        df = pd.DataFrame({
            "symbol": symbol,
            "date": pd.DatetimeIndex(series.index).astype("datetime64[ns]"),
            "close": series.astype("float64").values,
        })
        _atomic_write_parquet(df, self.bench_dir / _symbol_to_filename(symbol))

    def read_benchmark(self, symbol: str) -> pd.Series:
        path = self.bench_dir / _symbol_to_filename(symbol)
        if not path.exists():
            return pd.Series(dtype="float64", name=symbol)
        df = pd.read_parquet(path, columns=["date", "close"])
        return pd.Series(df["close"].values, index=pd.DatetimeIndex(df["date"]), name=symbol).sort_index()

    # ----------------------------------------------------------------- meta --
    def read_meta(self) -> pd.DataFrame:
        if not self.meta_path.exists():
            return pd.DataFrame(columns=META_COLUMNS)
        df = pd.read_parquet(self.meta_path)
        for col in META_COLUMNS:
            if col not in df.columns:
                df[col] = pd.NA
        return df[META_COLUMNS]

    def write_meta(self, df: pd.DataFrame) -> None:
        out = df.reindex(columns=META_COLUMNS).drop_duplicates("scheme_code", keep="last")
        out = out.sort_values("scheme_code").reset_index(drop=True)
        _atomic_write_parquet(out, self.meta_path)

    # ---------------------------------------------- full scheme list (all AMCs) --
    @property
    def all_schemes_path(self) -> Path:
        return self.meta_path.parent / "all_schemes.parquet"

    def write_all_schemes(self, df: pd.DataFrame) -> None:
        _atomic_write_parquet(df.reset_index(drop=True), self.all_schemes_path)

    def read_all_schemes(self) -> pd.DataFrame:
        if not self.all_schemes_path.exists():
            return pd.DataFrame()
        return pd.read_parquet(self.all_schemes_path)

    # --------------------------------------------------------------- scores --
    def write_scores(self, df: pd.DataFrame) -> None:
        _atomic_write_parquet(df, self.scores_path)
        df.to_csv(self.scores_path.with_suffix(".csv"), index=False)

    def read_scores(self) -> pd.DataFrame:
        if not self.scores_path.exists():
            return pd.DataFrame()
        return pd.read_parquet(self.scores_path)

    # ---------------------------------------------------------------- duckdb --
    def query(self, sql: str, params: list | None = None) -> pd.DataFrame:
        """Run ad-hoc SQL with views ``nav``, ``meta`` and ``scores`` registered.

        Example::

            store.query("SELECT category, COUNT(*) FROM scores GROUP BY 1")
        """
        with duckdb.connect() as con:
            if any(self.nav_dir.glob("*.parquet")):
                con.execute(f"CREATE VIEW nav AS SELECT * FROM read_parquet('{self.nav_dir.as_posix()}/*.parquet')")
            if self.meta_path.exists():
                con.execute(f"CREATE VIEW meta AS SELECT * FROM read_parquet('{self.meta_path.as_posix()}')")
            if self.scores_path.exists():
                con.execute(f"CREATE VIEW scores AS SELECT * FROM read_parquet('{self.scores_path.as_posix()}')")
            return con.execute(sql, params or []).df()
