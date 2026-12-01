# MF Quant Ranker — Indian Direct-Growth Equity Funds

Tracks, scores and ranks **Direct Plan – Growth** schemes in nine SEBI equity categories: **Large Cap, Large & Mid Cap,
Flexi Cap, Multi Cap, Mid Cap, Small Cap, Value/Contra, Focused and ELSS** using rolling returns, Sortino, downside capture and drawdown,
rather than trailing 1-year returns.

```
.
├── .github/workflows/daily_update.yml   # daily 23:45 IST refresh + scoring + alerts
├── config.py          # paths, categories, benchmarks, weights, thresholds
├── data_sources.py    # mfapi.in client (retries + rate limit), yfinance benchmarks, NAV cleaning
├── storage.py         # Parquet store + DuckDB queries
├── metrics.py         # rolling CAGR, Sortino, capture ratios, drawdown, composite score
├── pipeline.py        # CLI: ingest | score | run
├── alerts.py          # red-flag scan + Telegram / email notifiers
├── portfolio.py       # holdings import, scheme matching, per-fund review (CLI + engine)
├── remote_data.py     # downloads the nightly data bundle on hosted deployments
├── app.py             # Streamlit + Plotly dashboard
├── ui.py              # dashboard display helpers (portfolio review view)
├── watchlist.example.txt
├── tests/test_metrics.py
├── requirements.txt
└── data/              # created at runtime (git-ignored)
    ├── nav/<scheme_code>.parquet
    ├── benchmarks/<symbol>.parquet
    ├── meta/schemes.parquet
    └── processed/{scores.parquet, scores.csv, alerts.csv}
```

## Setup (Python 3.11+)

```bash
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Run

```bash
# 1. Ingest scheme metadata, full NAV histories and benchmarks, then score (first run ~5-10 min)
python pipeline.py run

# Later runs reuse cached data and are much faster. Individual steps:
python pipeline.py ingest            # add --force to re-download every NAV
python pipeline.py score

# Quick smoke test against the live API (only 40 detail requests)
python pipeline.py run --limit 40

# 2. Launch the dashboard
streamlit run app.py

# 3. Red-flag scan
cp watchlist.example.txt watchlist.txt   # optional: edit to list your holdings' scheme codes
python alerts.py                          # print only
python alerts.py --notify telegram        # or: email | both

# Tests
pytest -q
```

Ad-hoc SQL over the Parquet store:

```python
from storage import Store
Store().query("SELECT category, COUNT(*) n, AVG(composite_score) FROM scores GROUP BY 1")
```

## Reviewing your own portfolio

Export your holdings from any platform (Groww, INDmoney, Kuvera, ET Money, Paytm Money, or your own
sheet) as Excel or CSV. Only a fund-name column is required. ISIN, units, invested amount and current
value are used when present. Columns and header rows are detected automatically.

- **On the website:** open the **💼 My portfolio** tab and upload the file. It's analysed in memory
  for your browser session only and is never saved on the server.
- **On your PC (private):**
  ```bash
  python portfolio.py --template                     # optional: blank template in my_portfolio/
  python portfolio.py my_portfolio/holdings.xlsx     # Excel report saved to reports/
  ```
  `my_portfolio/`, `reports/` and all `.xlsx`/`.xls` files are git-ignored, so your holdings never
  reach GitHub.

For each fund the review:

1. Finds the exact scheme and plan (Direct/Regular, Growth/IDCW): first by ISIN, otherwise by fuzzy
   name matching against the full AMFI list. It handles renamed funds (for example "HDFC Mid-Cap
   Opportunities" → "HDFC Mid Cap") and rejects lookalikes. A name without "Direct" is treated as the
   Regular plan, following AMFI naming.
2. Measures the plan you hold against its benchmark: 1/3/5Y CAGR, the latest 3Y rolling excess,
   % of 5Y periods beating the benchmark, downside capture, drawdown, and the 4-quarter
   underperformance test.
   Sector funds (IT, banking/financial, infrastructure, pharma, FMCG, consumption, auto, energy,
   PSU, MNC, realty, metal) are judged against **their own sector index**, because that's what
   measures the fund manager. They're also shown against the **Nifty 500**, which tells you
   whether betting on that sector beat simply holding the whole market. Themes without an index
   on Yahoo Finance (manufacturing, transport, defence, rural, business cycle, ESG) stay on the
   Nifty 500.
3. Shows the fund's composite score and category rank, using its Direct-Growth twin.
4. For Regular plans, measures the 3-year return gap against the Direct plan of the same fund and
   estimates the cost in ₹ per year on your holding.
5. Assigns a signal (🔴 Underperforming, 🟠 Watch or 🟢 On track), lists the reasons, and names the
   top-ranked funds in the same category.

| Negative point | Points |
|---|---|
| 1Y return trailed benchmark at each of the last 4 quarter-ends | 2 |
| Bottom quartile of its category (below median: 1) | 2 |
| Latest 3Y rolling return below benchmark | 1 |
| Beat benchmark in fewer than 50% of 5Y periods | 1 |
| Currently more than 25% below its peak NAV | 1 |

The signal is **On track** at 0 points, **Watch** at 1–2 and **Underperforming** at 3 or more. Funds
with under 3 years of history are marked **Too new**, and debt or hybrid funds are marked
**Not assessed**.

Funds that can't be matched confidently (renamed, merged or not in AMFI's current list) are listed
separately. Add an `ISIN` or `Scheme Code` column for them. Signals describe past performance and are
not investment advice. Switching a fund means redeeming it, so check capital-gains tax and exit loads
first.

## Scoring

Funds need ≥ 5 years of NAV history. Every metric is turned into a **percentile within the fund's
SEBI category** (best = 1, worst = 0), so outliers can't skew the scale, then:

| Block | Weight | Inputs |
|---|---|---|
| 5Y rolling consistency vs benchmark | 40% | % of daily 5Y windows beating benchmark (50%), median excess 5Y CAGR (30%), worst 5Y CAGR (20%) |
| Downside protection | 30% | Geometric downside capture, last 5Y (50%, lower is better), 5Y max drawdown (50%) |
| Sortino | 20% | (5Y CAGR − 6.5%) / annualised downside deviation of daily returns |
| 3Y momentum | 10% | Average 3Y rolling excess over last 12 months (60%), latest 3Y excess (40%) |

Weights and sub-weights live in `config.ScoringConfig`.

## Benchmarks

| Category | Symbol (Yahoo) |
|---|---|
| Large Cap | `^NSEI` (Nifty 50) |
| All other ranked categories (Large & Mid, Flexi, Multi, Mid, Small, Value/Contra, Focused, ELSS) | `^CRSLDX` (Nifty 500) |

If a benchmark's history doesn't cover a fund's history, scoring falls back to Nifty 50 and records
which benchmark it used in the `benchmark` column. Override a symbol with the env vars
`MF_BENCH_LARGE`, `MF_BENCH_FLEXI`, `MF_BENCH_MID` and `MF_BENCH_SMALL`. These are **price**
indices, not Total Return indices, so excess returns are overstated by about the dividend yield
(~1–1.5% p.a.). Rankings within a category aren't affected, because every fund in it is measured
against the same index.

## Automation (GitHub Actions)

`.github/workflows/daily_update.yml` runs at **18:15 UTC (23:45 IST)** every day, and you can also
start it manually with `workflow_dispatch`. Each run:

1. restores `data/` from the Actions cache, so raw NAVs never go into git,
2. runs `python pipeline.py run` and `pytest`,
3. saves the cache again, runs the alert scan and notifies if any secrets are set,
4. commits `data/processed/scores.csv` and `alerts.csv`, and uploads `data/processed/` as an
   artifact.

Optional repository secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, or `SMTP_HOST`, `SMTP_PORT`,
`SMTP_USER`, `SMTP_PASSWORD`, `ALERT_EMAIL_TO`.

## Notes

- mfapi.in is a free community API. Requests are capped at 4/s across all threads (`MFAPI_MAX_RPS`)
  and are retried with exponential back-off on 429 and 5xx responses.
- Schemes classified as out of scope are only re-checked every 30 days, and NAVs fetched within the
  last 12 hours are reused.
- Schemes with no NAV in the last 21 days (merged or wound up) are excluded from scoring.
- This is a screening tool, not investment advice.

## Deploying to a website (Hostinger shared hosting + Streamlit Community Cloud)

Shared hosting can't run Python servers, so the dashboard runs free on Streamlit Community Cloud.
Your Hostinger subdomain (for example `funds.yourdomain.com`) shows it full-screen. Data flows like this:

```
GitHub Actions (nightly 23:45 IST) ──► data-latest release: mf-data.zip
                                              │  downloaded every few hours
Streamlit Community Cloud (app.py) ◄──────────┘
        ▲  embedded with ?embed=true
Hostinger: funds.yourdomain.com/index.html (hostinger/index.html)
```

1. **GitHub.** Create an empty **public** repo at https://github.com/new (no README). The release
   download needs a public repo. Then run, from the project folder:
   ```bash
   git init -b main
   git add .
   git commit -m "Initial commit"
   git remote add origin https://github.com/gr8rishabh/mf-quant-ranker.git
   git push -u origin main
   ```
2. **Run the pipeline once.** In the repo, go to **Actions → Daily NAV refresh & scoring → Run workflow**.
   The first run takes about 10 minutes. When it's done, **Releases** shows `data-latest` with
   `mf-data.zip`. If the publish step fails with a permissions error, set
   **Settings → Actions → General → Workflow permissions** to *Read and write*.
3. **Streamlit Cloud.** At https://share.streamlit.io, sign in with GitHub and choose
   **Create app → Deploy a public app from GitHub**. Pick the repo, branch `main`, file `app.py`,
   and the custom URL `mf-quant-ranker` (which `hostinger/index.html` already points to). Under
   **Advanced settings**, choose Python 3.12. No secrets are needed: the bundle URL defaults to
   this repo's release in `config.py`. To point at a fork, set the `DATA_BUNDLE_URL` secret.
4. **Hostinger.** In hPanel, go to **Websites → Manage → Domains → Subdomains** and create `funds`.
   In `hostinger/index.html`, replace both `https://YOUR-APP.streamlit.app` URLs with your app URL.
   Upload the file with **File Manager** into the subdomain's folder (`public_html/funds/`), then
   turn on free SSL for the subdomain under **Security → SSL**.

Notes: Community Cloud puts apps to sleep after about 12 hours with no visitors, and the next
visitor sees a "wake up" button (about 30 s). Pushing to `main` redeploys the app automatically.
