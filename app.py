"""Streamlit dashboard: ``streamlit run app.py``."""
from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import config
from alerts import alerts_frame, scan
from data_sources import DataSourceError, MFApiClient, SchemeDetail
from metrics import drawdown_series, growth_of_investment, rolling_cagr
from portfolio import analyse_portfolio, load_scheme_list, make_detail_fn, read_holdings, template_csv
from remote_data import ensure_fresh_data
from storage import Store
from ui import format_inr, render_review, short_name

st.set_page_config(page_title="MF Quant Ranker", page_icon="📈", layout="wide")

INVEST_AMOUNT = 1_000_000.0
PALETTE = ["#2563eb", "#dc2626", "#16a34a", "#d97706", "#6b7280"]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
@st.cache_resource
def get_store() -> Store:
    return Store()


def _mtime(path) -> float:
    return path.stat().st_mtime if path.exists() else 0.0


@st.cache_data(show_spinner=False)
def load_scores(_mtime_key: float) -> pd.DataFrame:
    return get_store().read_scores()


@st.cache_data(show_spinner=False)
def load_navs(codes: tuple[int, ...], _mtime_key: float) -> dict[int, pd.Series]:
    return get_store().read_navs(codes)


@st.cache_data(show_spinner=False)
def load_benchmark(symbol: str, _mtime_key: float) -> pd.Series:
    return get_store().read_benchmark(symbol)


def base_layout(fig: go.Figure, title: str, yfmt: str | None = None) -> go.Figure:
    fig.update_layout(title=title, hovermode="x unified", height=430,
                      margin=dict(l=10, r=10, t=50, b=10),
                      legend=dict(orientation="h", yanchor="bottom", y=1.0, x=0))
    if yfmt:
        fig.update_yaxes(tickformat=yfmt)
    return fig


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #
def bundle_url() -> str:
    try:
        secret = st.secrets.get("DATA_BUNDLE_URL", "")
    except Exception:  # no secrets.toml present (local runs)
        secret = ""
    return secret or config.DATA_BUNDLE_URL


@st.cache_data(ttl=3 * 3600, show_spinner="Fetching the latest fund data…")
def sync_remote_data(url: str) -> str:
    return ensure_fresh_data(url, config.DATA_DIR, config.DATA_BUNDLE_MAX_AGE_HOURS)


store = get_store()
try:
    data_status = sync_remote_data(bundle_url())
except (RuntimeError, ValueError, OSError) as exc:
    data_status = f"download failed: {exc}"
scores_key = _mtime(store.scores_path)
scores = load_scores(scores_key)

st.title("📈 Indian Direct-Growth Equity MF Ranker")
if scores.empty:
    st.error(f"No scores available ({data_status}). Run the pipeline locally, or set "
             "DATA_BUNDLE_URL to the GitHub Release bundle for hosted deployments.")
    st.code("python pipeline.py run", language="bash")
    st.stop()

as_of = pd.Timestamp(scores["as_of"].max())
computed = pd.Timestamp(scores["computed_at"].max())
st.caption(f"NAV data as of **{as_of:%d %b %Y}** · scores computed {computed:%d %b %Y %H:%M} IST · "
           f"metrics normalised within SEBI category · risk-free rate {config.SCORING.risk_free_rate:.1%}")

# --------------------------------------------------------------------------- #
# Sidebar filters
# --------------------------------------------------------------------------- #
with st.sidebar:
    st.header("Filters")
    cats = [c for c in config.TARGET_CATEGORIES if c in set(scores["category"])]
    sel_cats = st.multiselect("SEBI category", cats, default=cats)
    max_hist = float(max(scores["history_years"].max(), config.SCORING.min_history_years))
    min_hist = st.slider("Minimum history (years)", config.SCORING.min_history_years,
                         round(max_hist, 1), config.SCORING.min_history_years, 0.5)
    min_score = st.slider("Minimum composite score", 0, 100, 0, 5)
    search = st.text_input("Search AMC / fund name", placeholder="e.g. Parag, HDFC, Nippon")
    st.divider()
    st.markdown("**Score weights**  \n40% 5Y rolling consistency · 30% downside (capture + MDD) · "
                "20% Sortino · 10% 3Y momentum")

view = scores[scores["category"].isin(sel_cats)
              & (scores["history_years"] >= min_hist)
              & (scores["composite_score"] >= min_score)].copy()
if search.strip():
    q = search.strip().lower()
    view = view[view["scheme_name"].str.lower().str.contains(q, regex=False)
                | view["fund_house"].str.lower().str.contains(q, regex=False)]
view = view.sort_values("composite_score", ascending=False).reset_index(drop=True)
view.insert(0, "Rank", range(1, len(view) + 1))

k1, k2, k3, k4 = st.columns(4)
k1.metric("Funds shown", f"{len(view)}", f"of {len(scores)} scored")
k2.metric("Median 5Y rolling CAGR", f"{view['roll5_mean'].median():.1%}" if len(view) else "—")
k3.metric("Median downside capture", f"{view['downside_capture'].median():.0f}" if len(view) else "—")
k4.metric("Median 5Y max drawdown", f"{view['max_drawdown_5y'].median():.1%}" if len(view) else "—")

tab_lb, tab_cmp, tab_pf, tab_alerts, tab_method = st.tabs(
    ["🏆 Leaderboard", "🔍 Compare funds", "💼 My portfolio", "🚩 Red flags", "📐 Methodology"])

# --------------------------------------------------------------------------- #
# Leaderboard
# --------------------------------------------------------------------------- #
with tab_lb:
    if view.empty:
        st.info("No funds match the current filters.")
    else:
        table = view.assign(
            roll5_mean=view["roll5_mean"] * 100, roll5_min=view["roll5_min"] * 100,
            max_drawdown_5y=view["max_drawdown_5y"] * 100, cagr_5y=view["cagr_5y"] * 100,
        )
        cols = ["Rank", "scheme_name", "category", "rank_in_category", "composite_score",
                "roll5_mean", "roll5_pct_beat", "roll5_min", "sortino_5y", "downside_capture",
                "upside_capture", "max_drawdown_5y", "cagr_5y", "history_years", "benchmark_name"]
        st.dataframe(
            table[cols], hide_index=True, width="stretch", height=560,
            column_config={
                "scheme_name": st.column_config.TextColumn("Fund", width="large"),
                "category": "Category",
                "rank_in_category": st.column_config.NumberColumn("Cat. rank", format="%d"),
                "composite_score": st.column_config.ProgressColumn(
                    "Score", min_value=0, max_value=100, format="%.1f"),
                "roll5_mean": st.column_config.NumberColumn("5Y avg rolling %", format="%.2f"),
                "roll5_pct_beat": st.column_config.NumberColumn("5Y % beat bench", format="%.0f%%"),
                "roll5_min": st.column_config.NumberColumn("5Y worst %", format="%.2f"),
                "sortino_5y": st.column_config.NumberColumn("Sortino", format="%.2f"),
                "downside_capture": st.column_config.NumberColumn("Down capture", format="%.0f"),
                "upside_capture": st.column_config.NumberColumn("Up capture", format="%.0f"),
                "max_drawdown_5y": st.column_config.NumberColumn("Max DD 5Y %", format="%.1f"),
                "cagr_5y": st.column_config.NumberColumn("5Y CAGR %", format="%.2f"),
                "history_years": st.column_config.NumberColumn("History (y)", format="%.1f"),
                "benchmark_name": "Benchmark",
            },
        )
        st.download_button("Download leaderboard (CSV)", view.to_csv(index=False).encode(),
                           file_name=f"mf_leaderboard_{as_of:%Y%m%d}.csv", mime="text/csv")

# --------------------------------------------------------------------------- #
# Comparison
# --------------------------------------------------------------------------- #
with tab_cmp:
    options = view if not view.empty else scores
    labels = {int(r.scheme_code): f"{short_name(r.scheme_name)} · {r.category} · {r.composite_score:.0f}"
              for r in options.itertuples()}
    default = list(labels)[:2]
    picked = st.multiselect("Select 2–4 funds", list(labels), default=default,
                            format_func=lambda c: labels[c], max_selections=4)
    show_bench = st.checkbox("Overlay benchmark", value=True)

    if len(picked) < 2:
        st.info("Pick at least two funds to compare.")
    else:
        navs = load_navs(tuple(sorted(picked)), _mtime(store.nav_dir))
        picked = [c for c in picked if c in navs]
        info = scores.set_index("scheme_code").loc[picked]
        common_start = max(navs[c].index[0] for c in picked)

        bench_sym = info["benchmark"].mode().iat[0]
        bench = load_benchmark(bench_sym, _mtime(store.bench_dir))
        bench_label = config.BENCHMARK_LABELS.get(bench_sym, bench_sym)

        series: list[tuple[str, pd.Series, str, str]] = [
            (short_name(info.loc[c, "scheme_name"], 34), navs[c], PALETTE[i], "solid")
            for i, c in enumerate(picked)
        ]
        if show_bench and not bench.empty:
            series.append((f"{bench_label} (price)", bench, PALETTE[4], "dot"))

        # Growth of ₹10 lakh
        fig = go.Figure()
        for name, s, color, dash in series:
            g = growth_of_investment(s, INVEST_AMOUNT, start=common_start)
            fig.add_trace(go.Scatter(x=g.index, y=g.values, name=name, line=dict(color=color, dash=dash),
                                     customdata=[format_inr(v) for v in g.values],
                                     hovertemplate="%{customdata}<extra>" + name + "</extra>"))
        base_layout(fig, f"Growth of ₹10,00,000 invested on {common_start:%d %b %Y}")
        fig.update_yaxes(tickprefix="₹", separatethousands=True)
        st.plotly_chart(fig, width="stretch")

        c1, c2 = st.columns(2)
        with c1:
            fig = go.Figure()
            for name, s, color, dash in series:
                r3 = rolling_cagr(s, 3.0)
                r3 = r3[r3.index >= common_start]
                fig.add_trace(go.Scatter(x=r3.index, y=r3.values, name=name,
                                         line=dict(color=color, dash=dash),
                                         hovertemplate="%{y:.1%}<extra>" + name + "</extra>"))
            fig.add_hline(y=0, line_width=1, line_color="#9ca3af")
            st.plotly_chart(base_layout(fig, "3-year rolling CAGR", ".0%"), width="stretch")
        with c2:
            fig = go.Figure()
            for name, s, color, dash in series:
                dd = drawdown_series(s[s.index >= common_start])
                fig.add_trace(go.Scatter(x=dd.index, y=dd.values, name=name,
                                         line=dict(color=color, dash=dash, width=1.5),
                                         fill="tozeroy" if dash == "solid" else None,
                                         hovertemplate="%{y:.1%}<extra>" + name + "</extra>"))
            st.plotly_chart(base_layout(fig, "Drawdown (underwater) from running peak", ".0%"),
                            width="stretch")

        metrics_tbl = info[["scheme_name", "composite_score", "roll5_mean", "roll5_pct_beat",
                            "roll3_mean", "sortino_5y", "downside_capture", "upside_capture",
                            "max_drawdown_5y", "volatility_5y", "cagr_5y"]].copy()
        metrics_tbl["scheme_name"] = metrics_tbl["scheme_name"].map(short_name)
        st.dataframe(
            metrics_tbl.style.format({
                "composite_score": "{:.1f}", "roll5_mean": "{:.2%}", "roll5_pct_beat": "{:.0f}%",
                "roll3_mean": "{:.2%}", "sortino_5y": "{:.2f}", "downside_capture": "{:.0f}",
                "upside_capture": "{:.0f}", "max_drawdown_5y": "{:.1%}", "volatility_5y": "{:.1%}",
                "cagr_5y": "{:.2%}",
            }),
            width="stretch",
        )

# --------------------------------------------------------------------------- #
# Red flags
# --------------------------------------------------------------------------- #
with tab_alerts:
    st.markdown(f"Flags a fund if its **1Y rolling return trailed its benchmark at each of the last "
                f"{config.ALERT_UNDERPERF_QUARTERS} quarter-ends**, or its **current drawdown exceeds "
                f"{config.ALERT_DRAWDOWN_THRESHOLD:.0%}**.")
    scope = st.radio("Scan", ["Funds in current view", "Last saved scan (alerts.csv)"], horizontal=True)
    if scope.startswith("Last"):
        if store.alerts_path.exists():
            saved = pd.read_csv(store.alerts_path)
            st.dataframe(saved, hide_index=True, width="stretch") if not saved.empty \
                else st.success("Last scan found no red flags.")
        else:
            st.info("No saved scan yet. Run `python alerts.py`.")
    elif view.empty:
        st.info("No funds in the current view.")
    else:
        with st.spinner(f"Scanning {len(view)} funds…"):
            found = alerts_frame(scan(store, view))
        if found.empty:
            st.success(f"No red flags among {len(view)} funds.")
        else:
            st.warning(f"{found['scheme_code'].nunique()} fund(s) flagged.")
            st.dataframe(found, hide_index=True, width="stretch")

# --------------------------------------------------------------------------- #
# My portfolio
# --------------------------------------------------------------------------- #
@st.cache_data(ttl=24 * 3600, show_spinner=False, max_entries=2000)
def fetch_public_scheme(code: int) -> SchemeDetail | None:
    """Public NAV history for one scheme code (shared cache; holds no user data)."""
    try:
        return MFApiClient().scheme_detail(int(code))
    except DataSourceError:
        return None


@st.cache_data(ttl=24 * 3600, show_spinner=False)
def load_all_schemes(_key: float) -> pd.DataFrame:
    return load_scheme_list(get_store())


with tab_pf:
    st.markdown("Upload an Excel or CSV export of your holdings: Groww, INDmoney, Kuvera, ET Money, "
                "Paytm Money, or your own sheet. A fund-name column is required; ISIN, units, invested "
                "amount and current value are used when present. Regular and Direct plans are both supported.")
    st.caption("🔒 Your file is analysed in memory for this browser session only. It is never saved on the "
               "server; only public scheme codes are looked up on mfapi.in to fetch NAV histories.")
    up_col, tpl_col = st.columns([4, 1])
    upload = up_col.file_uploader("Holdings file", type=["csv", "xlsx", "xls"], label_visibility="collapsed")
    tpl_col.download_button("Template CSV", template_csv(), file_name="holdings_template.csv", mime="text/csv")

    if upload is None:
        st.session_state.pop("pf_review", None)
        st.session_state.pop("pf_key", None)
        st.info("Signals: 🔴 Underperforming · 🟠 Watch · 🟢 On track — based on rolling returns vs the "
                "benchmark, category rank, downside risk and the 4-quarter underperformance test.")
    else:
        file_key = (upload.name, upload.size, upload.file_id if hasattr(upload, "file_id") else "")
        if st.session_state.get("pf_key") != file_key:
            try:
                holdings_raw = read_holdings(upload.getvalue(), upload.name)
            except ValueError as exc:
                st.error(str(exc))
                holdings_raw = None
            if holdings_raw is not None:
                with st.spinner(f"Matching {len(holdings_raw)} holdings and checking each against its benchmark…"):
                    detail_fn = make_detail_fn(store, fetch=fetch_public_scheme)
                    review = analyse_portfolio(
                        holdings_raw, scores, load_all_schemes(_mtime(store.all_schemes_path)), detail_fn,
                        lambda sym: load_benchmark(sym, _mtime(store.bench_dir)))
                st.session_state["pf_review"], st.session_state["pf_key"] = review, file_key
        if "pf_review" in st.session_state:
            render_review(st.session_state["pf_review"])
    st.caption("Signals are computed from past performance and are not investment advice. Before switching "
               "funds, consider capital-gains tax, exit loads and your own goals and time horizon.")

# --------------------------------------------------------------------------- #
# Methodology
# --------------------------------------------------------------------------- #
with tab_method:
    st.markdown(
        """
**Universe** — Direct Plan · Growth option schemes in the SEBI Large Cap, Large & Mid Cap,
Flexi Cap, Multi Cap, Mid Cap, Small Cap, Value/Contra, Focused and ELSS categories, with ≥ 5 years
of NAV history and a NAV in the last 3 weeks. Value and Contra funds are ranked together because
SEBI lets an AMC run only one of the two. Sectoral/thematic and index funds are not ranked (their
peers aren't comparable), but the portfolio review still tests them against the Nifty 500.

**Rolling returns** — CAGR over every 3Y / 5Y window ending on each trading day across the full
history. *% beat* is the share of windows where the fund's CAGR exceeded the benchmark's over the
identical window.

**Sortino** — (5Y CAGR − 6.5%) ÷ annualised downside deviation of daily returns below the daily
6.5% hurdle.

**Downside capture** — geometric mean fund return ÷ geometric mean benchmark return over months
in which the benchmark fell (last 5 years). Below 100 = fund fell less than the market.

**Max drawdown** — worst peak-to-trough NAV decline over the last 5 years.

**Composite score (0–100)** — every metric is converted to a within-category percentile
(best = 1, worst = 0), blended into four blocks, then weighted:

| Block | Weight | Inputs |
|---|---|---|
| 5Y rolling consistency | 40% | 50% % windows beating benchmark · 30% median excess CAGR · 20% worst 5Y CAGR |
| Downside protection | 30% | 50% downside capture (lower better) · 50% 5Y max drawdown |
| Sortino | 20% | 5Y Sortino ratio |
| 3Y momentum | 10% | 60% avg 3Y rolling excess over last 12 months · 40% latest 3Y excess |

**Caveats** — benchmarks are Yahoo Finance *price* indices (not TRI), so excess returns are
overstated by roughly the index dividend yield (~1–1.5% p.a.). Scores are relative within a
category, so a category with few funds produces coarse scores. Past performance does not
guarantee future returns; this tool is a screening aid, not investment advice.
"""
    )
