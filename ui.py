"""Shared Streamlit display helpers (used by app.py; importable for tests)."""
from __future__ import annotations

import pandas as pd
import plotly.express as px
import streamlit as st

from portfolio import SIGNAL_ORDER

def format_inr(value: float) -> str:
    """Indian digit grouping: 1234567.8 -> '₹12,34,568'."""
    if pd.isna(value):
        return "—"
    neg = value < 0
    s = f"{abs(value):.0f}"
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        s = ",".join(groups) + "," + tail
    return f"{'-' if neg else ''}₹{s}"


def short_name(name: str, width: int = 42) -> str:
    for token in (" - Direct Plan", " Direct Plan", "-Direct Plan", " - Direct", " Direct",
                  " - Regular Plan", " Regular Plan", "-Regular Plan", " - Regular", " - Growth"):
        idx = name.find(token)
        if idx > 0:
            name = name[:idx]
            break
    return name if len(name) <= width else name[: width - 1] + "…"


SIGNAL_ICON = {"Underperforming": "🔴", "Watch": "🟠", "On track": "🟢", "Too new": "⚪", "Not assessed": "⚪"}


def render_quarter_checks(checks: list[dict], bench: str) -> None:
    """Small table: past-year return of the fund vs its index at each quarter-end."""
    rows = []
    for q in checks:
        gap = (q["fund_1y"] - q["bench_1y"]) * 100
        rows.append({
            "Checked on": f"{pd.Timestamp(q['date']):%d %b %Y}",
            "Fund, past 12 months": f"{q['fund_1y']:+.1%}",
            f"{bench}, past 12 months": f"{q['bench_1y']:+.1%}",
            "Result": f"{'✅ ahead' if gap >= 0 else '❌ behind'} by {abs(gap):.1f} points",
        })
    st.caption("Past-year return at each quarter-end: did the fund beat the index over the 12 months "
               "up to that date?")
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


def render_review(review) -> None:
    h, s = review.holdings, review.summary
    if h.empty:
        st.warning("None of the rows could be matched to a mutual fund scheme.")
    else:
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Portfolio value", format_inr(s.get("total_value")))
        gain = s.get("gain_pct")
        k2.metric("Invested", format_inr(s.get("total_invested")),
                  f"{gain:+.1%} overall" if gain is not None and pd.notna(gain) else None)
        k3.metric("Funds reviewed", f"{s['n_funds']}",
                  f"{s['n_unmatched']} not matched" if s["n_unmatched"] else None, delta_color="inverse")
        k4.metric("Regular plans", f"{s['n_regular']} funds",
                  f"≈{format_inr(s['est_annual_cost_regular'])}/yr vs Direct" if s["n_regular"] else None,
                  delta_color="inverse")

        cols = st.columns(len(SIGNAL_ORDER))
        for col, sig in zip(cols, SIGNAL_ORDER):
            n = s["count_by_signal"].get(sig, 0)
            col.metric(f"{SIGNAL_ICON[sig]} {sig}", f"{n} funds",
                       format_inr(s["value_by_signal"].get(sig, 0)) if n else None, delta_color="off")

        table = h.assign(
            fund_short=h["fund"].map(lambda n: short_name(n, 48)),
            signal_label=h["signal"].map(lambda x: f"{SIGNAL_ICON.get(x, '')} {x}"),
            weight_pct=h["weight"] * 100, cagr_3y_pct=h["cagr_3y"] * 100, excess_3y_pp=h["excess_3y"] * 100,
            excess_mkt_pp=h["excess_3y_market"] * 100,
            max_dd_pct=h["max_drawdown_5y"] * 100, direct_gap_pp=h["direct_extra_return"] * 100,
        )
        st.dataframe(
            table[["signal_label", "fund_short", "plan", "category", "current_value", "weight_pct", "cagr_3y_pct",
                   "benchmark", "excess_3y_pp", "excess_mkt_pp", "roll5_pct_beat", "score", "category_rank",
                   "max_dd_pct", "direct_gap_pp", "est_annual_cost"]],
            hide_index=True, width="stretch",
            column_config={
                "signal_label": "Signal", "fund_short": st.column_config.TextColumn("Fund", width="large"),
                "plan": "Plan", "category": "Category",
                "current_value": st.column_config.NumberColumn("Value ₹", format="localized"),
                "weight_pct": st.column_config.NumberColumn("Share of portfolio %", format="%.1f"),
                "cagr_3y_pct": st.column_config.NumberColumn(
                    "Growth per year, 3Y %", format="%.1f",
                    help="Average yearly growth over the last 3 years"),
                "benchmark": st.column_config.TextColumn(
                    "Compared with", help="The fund's own index: its sector index for sector funds, "
                                          "otherwise the Nifty 500 (Nifty 50 for Large Cap)"),
                "excess_3y_pp": st.column_config.NumberColumn(
                    "vs own index, per year %", format="%+.1f",
                    help="How much faster (+) or slower (−) the fund grew each year than its own index over "
                         "the last 3 years. This judges the fund manager."),
                "excess_mkt_pp": st.column_config.NumberColumn(
                    "vs Nifty 500, per year %", format="%+.1f",
                    help="How much faster (+) or slower (−) the fund grew each year than the whole market over "
                         "the last 3 years. For sector funds this shows whether the sector bet paid off."),
                "roll5_pct_beat": st.column_config.NumberColumn(
                    "Beat index (5Y periods)", format="%.0f%%",
                    help="Share of all 5-year holding periods since launch in which the fund beat its index"),
                "score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%.0f"),
                "category_rank": st.column_config.TextColumn("Rank in category", help="e.g. 3/22 = 3rd of 22"),
                "max_dd_pct": st.column_config.NumberColumn(
                    "Worst fall, 5Y %", format="%.1f",
                    help="Biggest drop from a peak NAV during the last 5 years"),
                "direct_gap_pp": st.column_config.NumberColumn(
                    "Direct plan grows more, %/yr", format="%.2f",
                    help="How much more the Direct plan of the same fund grew per year over 3 years"),
                "est_annual_cost": st.column_config.NumberColumn(
                    "Regular plan cost ₹/yr", format="localized",
                    help="Approximate yearly cost of holding the Regular plan instead of Direct"),
            },
        )
        st.caption("Sector funds (IT, banking, infra, pharma, consumption…) are judged against their own sector "
                   "index, and also shown against the Nifty 500 so you can see whether the sector itself kept up "
                   "with the market. Open a fund below for a plain-language explanation.")

        left, right = st.columns([3, 2])
        with left:
            st.subheader("Why each fund got its signal")
            for r in h.itertuples(index=False):
                title = f"{SIGNAL_ICON.get(r.signal, '')} {short_name(r.fund, 60)} — {r.signal}"
                with st.expander(title, expanded=r.signal in ("Underperforming", "Watch")):
                    for reason in str(r.reasons).split("; "):
                        if reason and reason != "nan":
                            st.markdown(f"- {reason}")
                    checks = getattr(r, "quarter_checks", None)
                    if isinstance(checks, list) and checks:
                        render_quarter_checks(checks, r.benchmark or "index")
                    if r.plan == "Regular" and pd.notna(r.direct_extra_return):
                        st.markdown(f"- Regular plan: the Direct plan of this same fund grew "
                                    f"**{r.direct_extra_return * 100:.2f}% a year more** over 3 years, because "
                                    f"of its lower fees (≈ {format_inr(r.est_annual_cost)} a year on your "
                                    f"holding). Switching plans counts as selling: check capital-gains tax "
                                    f"and exit load first.")
                    if isinstance(r.top_alternatives, str) and r.top_alternatives:
                        st.markdown(f"- Top-ranked in the same category: {r.top_alternatives}")
                    if r.match_confidence != "high" or (isinstance(r.match_note, str) and r.match_note):
                        st.caption(f"Matched “{r.input_name}” → {r.fund} ({r.match_confidence} confidence"
                                   f"{'; ' + r.match_note if isinstance(r.match_note, str) and r.match_note else ''})")
        with right:
            alloc = h.groupby("category", as_index=False)["current_value"].sum()
            if alloc["current_value"].notna().any():
                fig = px.pie(alloc, names="category", values="current_value", hole=0.45,
                             title="Allocation by category")
                fig.update_traces(textinfo="percent+label", hovertemplate="%{label}: ₹%{value:,.0f}<extra></extra>")
                fig.update_layout(showlegend=False, margin=dict(l=10, r=10, t=50, b=10), height=360)
                st.plotly_chart(fig, width="stretch")
            amc = h.groupby("fund_house", as_index=False)["current_value"].sum().sort_values("current_value")
            if amc["current_value"].notna().any():
                fig = px.bar(amc, x="current_value", y="fund_house", orientation="h", title="Exposure by AMC")
                fig.update_layout(xaxis_title=None, yaxis_title=None, margin=dict(l=10, r=10, t=50, b=10),
                                  height=max(240, 32 * len(amc) + 80))
                st.plotly_chart(fig, width="stretch")

        st.download_button("Download this review (CSV)",
                           h.drop(columns=["quarter_checks"], errors="ignore").to_csv(index=False).encode(),
                           file_name="portfolio_review.csv", mime="text/csv")

    if not review.unmatched.empty:
        st.warning("These rows couldn't be matched confidently (renamed, merged or unlisted funds). "
                   "Add an **ISIN** or **Scheme Code** column for them and upload again:\n\n"
                   + "\n".join(f"- {n}" for n in review.unmatched["input_name"]))
