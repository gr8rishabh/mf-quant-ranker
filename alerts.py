"""Red-flag alert module.

Rules (evaluated per tracked fund):

1. **Persistent underperformance** - the fund's 1-year rolling return trailed
   its benchmark's 1-year rolling return at each of the last N completed
   quarter-ends (default 4 consecutive quarters).
2. **Deep drawdown** - the fund's current drawdown from its all-time high NAV is
   worse than the threshold (default -25%).

Tracked funds come from ``watchlist.txt`` (one scheme code per line, ``#``
comments allowed), ``--codes``, or, if neither is given, the top-N funds per
category from the latest scores.

Usage::

    python alerts.py                         # scan + print
    python alerts.py --notify telegram       # needs TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
    python alerts.py --notify email          # needs SMTP_* env vars (see send_email)
"""
from __future__ import annotations

import argparse
import logging
import os
import smtplib
import ssl
import sys
from dataclasses import asdict, dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Iterable

import pandas as pd
import requests

import config
from metrics import align_to, drawdown_series, rolling_cagr
from storage import Store

log = logging.getLogger("alerts")


@dataclass(frozen=True)
class Alert:
    scheme_code: int
    scheme_name: str
    category: str
    rule: str
    detail: str
    severity: str  # "high" | "medium"


# --------------------------------------------------------------------------- #
# Rules
# --------------------------------------------------------------------------- #
def quarterly_underperformance(fund_nav: pd.Series, bench: pd.Series,
                               quarters: int = config.ALERT_UNDERPERF_QUARTERS
                               ) -> tuple[bool, pd.DataFrame]:
    """Compare 1Y rolling returns at the last ``quarters`` completed quarter-ends.

    Returns (flag, table) where table has columns fund_1y, bench_1y, excess.
    The flag is True only if the fund trailed at *every* one of those quarters.
    """
    f1 = rolling_cagr(fund_nav, 1.0)
    b1 = rolling_cagr(bench, 1.0)
    if f1.empty or b1.empty:
        return False, pd.DataFrame()
    last = f1.index[-1]
    qe = pd.date_range(end=last, periods=quarters + 1, freq="QE")
    qe = qe[qe <= last][-quarters:]
    if len(qe) < quarters:
        return False, pd.DataFrame()
    table = pd.DataFrame({
        "fund_1y": align_to(qe, f1, tolerance_days=10),
        "bench_1y": align_to(qe, b1, tolerance_days=10),
    })
    table["excess"] = table["fund_1y"] - table["bench_1y"]
    if table["excess"].isna().any():
        return False, table
    return bool((table["excess"] < 0).all()), table


def deep_drawdown(fund_nav: pd.Series, threshold: float = config.ALERT_DRAWDOWN_THRESHOLD
                  ) -> tuple[bool, float, pd.Timestamp | None]:
    dd = drawdown_series(fund_nav)
    if dd.empty:
        return False, float("nan"), None
    cur = float(dd.iloc[-1])
    peak_date = fund_nav[: dd.index[-1]].idxmax() if cur < 0 else dd.index[-1]
    return cur <= -abs(threshold), cur, peak_date


def evaluate_fund(code: int, name: str, category: str, nav: pd.Series, bench: pd.Series,
                  bench_name: str, quarters: int = config.ALERT_UNDERPERF_QUARTERS,
                  dd_threshold: float = config.ALERT_DRAWDOWN_THRESHOLD) -> list[Alert]:
    alerts: list[Alert] = []
    flag, table = quarterly_underperformance(nav, bench, quarters)
    if flag:
        parts = ", ".join(f"{d:%b-%y}: {r.excess * 100:+.1f}pp" for d, r in table.iterrows())
        alerts.append(Alert(code, name, category, f"1Y return trailed {bench_name} for {quarters} quarters",
                            parts, "high"))
    dflag, cur, peak = deep_drawdown(nav, dd_threshold)
    if dflag:
        alerts.append(Alert(code, name, category, f"Drawdown worse than -{dd_threshold:.0%}",
                            f"Current drawdown {cur:.1%} from peak on {peak:%d-%b-%Y}",
                            "high" if cur <= -1.4 * dd_threshold else "medium"))
    return alerts


# --------------------------------------------------------------------------- #
# Universe selection
# --------------------------------------------------------------------------- #
def read_watchlist(path: Path = config.WATCHLIST_FILE) -> list[int]:
    if not path.exists():
        return []
    codes: list[int] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        token = line.split("#", 1)[0].strip()
        if token.isdigit():
            codes.append(int(token))
    return codes


def resolve_tracked(scores: pd.DataFrame, codes: Iterable[int] | None, top_n: int) -> pd.DataFrame:
    if scores.empty:
        return scores
    codes = list(codes or [])
    if codes:
        return scores[scores["scheme_code"].isin(codes)]
    return scores[scores["rank_in_category"] <= top_n]


def scan(store: Store, tracked: pd.DataFrame,
         quarters: int = config.ALERT_UNDERPERF_QUARTERS,
         dd_threshold: float = config.ALERT_DRAWDOWN_THRESHOLD) -> list[Alert]:
    if tracked.empty:
        return []
    navs = store.read_navs(tracked["scheme_code"])
    bench_cache: dict[str, pd.Series] = {}
    out: list[Alert] = []
    for rec in tracked.itertuples(index=False):
        nav = navs.get(int(rec.scheme_code))
        if nav is None or nav.empty:
            continue
        sym = rec.benchmark
        if sym not in bench_cache:
            bench_cache[sym] = store.read_benchmark(sym)
        out.extend(evaluate_fund(int(rec.scheme_code), rec.scheme_name, rec.category, nav,
                                 bench_cache[sym], getattr(rec, "benchmark_name", sym),
                                 quarters, dd_threshold))
    return out


def alerts_frame(alerts: list[Alert]) -> pd.DataFrame:
    cols = ["scheme_code", "scheme_name", "category", "rule", "detail", "severity"]
    return pd.DataFrame([asdict(a) for a in alerts], columns=cols)


def format_message(alerts: list[Alert], as_of: str) -> str:
    if not alerts:
        return f"MF Tracker ({as_of}): no red flags on tracked funds."
    lines = [f"MF Tracker red flags - {as_of}", ""]
    for a in alerts:
        icon = "[HIGH]" if a.severity == "high" else "[MED]"
        lines.append(f"{icon} {a.scheme_name} ({a.category})")
        lines.append(f"   {a.rule}")
        lines.append(f"   {a.detail}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Notifiers
# --------------------------------------------------------------------------- #
def send_telegram(text: str, token: str | None = None, chat_id: str | None = None,
                  timeout: float = 20.0) -> None:
    """Send a plain-text Telegram message (split into 4000-char chunks).

    Env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.
    """
    token = token or os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = chat_id or os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for start in range(0, len(text), 4000):
        resp = requests.post(url, data={"chat_id": chat_id, "text": text[start:start + 4000],
                                        "disable_web_page_preview": "true"}, timeout=timeout)
        if resp.status_code != 200:
            raise RuntimeError(f"Telegram API error {resp.status_code}: {resp.text[:200]}")


def send_email(subject: str, body: str, to_addrs: list[str] | None = None) -> None:
    """Send an email over SMTP with TLS.

    Env: SMTP_HOST, SMTP_PORT (default 465 SSL; 587 uses STARTTLS), SMTP_USER,
    SMTP_PASSWORD, ALERT_EMAIL_FROM (defaults to SMTP_USER),
    ALERT_EMAIL_TO (comma-separated).
    """
    host = os.getenv("SMTP_HOST")
    port = int(os.getenv("SMTP_PORT", "465"))
    user = os.getenv("SMTP_USER")
    password = os.getenv("SMTP_PASSWORD")
    sender = os.getenv("ALERT_EMAIL_FROM", user or "")
    recipients = to_addrs or [a.strip() for a in os.getenv("ALERT_EMAIL_TO", "").split(",") if a.strip()]
    if not (host and user and password and recipients):
        raise RuntimeError("SMTP_HOST, SMTP_USER, SMTP_PASSWORD and ALERT_EMAIL_TO must be set")
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, ", ".join(recipients)
    msg.set_content(body)
    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=context, timeout=30) as smtp:
            smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls(context=context)
            smtp.login(user, password)
            smtp.send_message(msg)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Scan tracked funds for red flags")
    p.add_argument("--codes", nargs="*", type=int, help="scheme codes to track (overrides watchlist)")
    p.add_argument("--watchlist", type=Path, default=config.WATCHLIST_FILE)
    p.add_argument("--top", type=int, default=config.ALERT_DEFAULT_TOP_N,
                   help="top-N per category when no watchlist/codes are given")
    p.add_argument("--quarters", type=int, default=config.ALERT_UNDERPERF_QUARTERS)
    p.add_argument("--drawdown", type=float, default=config.ALERT_DRAWDOWN_THRESHOLD)
    p.add_argument("--notify", choices=("none", "telegram", "email", "both"), default="none")
    p.add_argument("--only-if-flags", action="store_true", help="skip notification when nothing is flagged")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    store = Store()
    scores = store.read_scores()
    if scores.empty:
        log.error("No scores found. Run `python pipeline.py run` first.")
        return 1
    codes = args.codes or read_watchlist(args.watchlist)
    tracked = resolve_tracked(scores, codes, args.top)
    log.info("Scanning %d tracked funds", len(tracked))
    alerts = scan(store, tracked, args.quarters, args.drawdown)
    alerts_frame(alerts).to_csv(store.alerts_path, index=False)
    as_of = f"{pd.Timestamp(scores['as_of'].max()):%d-%b-%Y}"
    message = format_message(alerts, as_of)
    print(message)

    if args.notify != "none" and (alerts or not args.only_if_flags):
        try:
            if args.notify in ("telegram", "both"):
                send_telegram(message)
            if args.notify in ("email", "both"):
                send_email(f"MF Tracker: {len(alerts)} red flag(s) - {as_of}", message)
            log.info("Notification sent via %s", args.notify)
        except (RuntimeError, OSError, smtplib.SMTPException, requests.RequestException) as exc:
            log.error("Notification failed: %s", exc)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
