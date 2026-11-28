# MF Quant Ranker — Indian Direct-Growth Equity Funds

Tracks, scores and ranks **Direct Plan – Growth** schemes in the SEBI **Large Cap, Flexi Cap,
Mid Cap and Small Cap** categories using rolling returns, Sortino, downside capture and drawdown,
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
├── app.py             # Streamlit + Plotly dashboard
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
| Flexi / Mid / Small Cap | `^CRSLDX` (Nifty 500) |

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
