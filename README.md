# Crypto Research Desk

A personal, public-data-only cryptocurrency research desk in Python (CCXT, Pandas, DuckDB).

It fetches real public OKX candles, funding history, tickers, and public RSS news; detects
volume and funding anomalies; scores news sentiment; generates bounded strategy candidates;
backtests them with realistic costs and no look-ahead; validates them on an untouched holdout
with an independent simulator; controls risk in a separate module; runs a **simulated**
paper-trading account; sends Telegram notifications (or records dry-run messages locally); and
writes an automated daily Markdown report. An optional machine-learning signal generator
(cost-aware L2 logistic regression) trains causally on the training window only and must pass
the same holdout gates and paper-trading eligibility rules; the rule templates remain the
baseline.

**Safety:** it never reads exchange API keys, never accesses funded accounts, and never sends
real orders. Only `src/crypto_desk/safety.py` imports `ccxt` and it exposes public read methods
only. Paper fills exist only in DuckDB.

## Quick start

```bash
uv sync --extra dev
uv run desk init                 # create data/desk.duckdb and the paper account
uv run desk daily                # fetch, analyze, research, paper trade, report, notify
uv run desk status               # stored counts, experiments, validations, paper state
uv run desk report daily         # regenerate the report from stored data
```

The report is written to `reports/daily_<YYYY-MM-DD>.md`. DuckDB data lives in
`data/desk.duckdb`. Reports and alerts never invent values: missing data is shown as `n/a` or
as an explicit empty-section note.

Without `uv` on Windows: `.venv/Scripts/python.exe -m crypto_desk <command>`; on macOS/Linux:
`.venv/bin/python -m crypto_desk <command>`. You can also install and run `desk` directly.

## Verify real data and tests

```bash
uv run pytest                                            # offline tests (live network tests skip)
RUN_NETWORK_TESTS=1 uv run pytest tests/test_network.py  # live public OKX check (Git Bash)
uv run desk data verify                                  # refetch recent bars and compare with DuckDB
uv run desk data quality                                 # gap / OHLC / duplicate checks
uv run desk report daily                                 # inspect the generated Markdown
```

On PowerShell, set `$env:RUN_NETWORK_TESTS = "1"` before the live test.

## Commands

| Command | What it does |
| --- | --- |
| `desk init` | Create schema, directories, and the paper account. |
| `desk status` | Show stored data counts, experiments, validations, paper state, latest report. |
| `desk data fetch` | Fetch public closed candles, funding rates, and live tickers. |
| `desk data verify` | Compare recent stored closed bars with the exchange feed. |
| `desk data quality` | Show recent data-quality checks. |
| `desk anomalies detect` / `list` | Recompute and list causal volume/funding anomalies. |
| `desk news fetch` / `list` | Fetch public RSS feeds, score lexicon sentiment, list articles. |
| `desk strategies generate [--include-ml]` / `list` | Generate the bounded candidate grid and list the registry. |
| `desk backtest run --strategy-id ID` | Exploratory full-sample backtest (in-sample only, recorded). |
| `desk research run [--include-ml]` | Generate, screen on train, select one candidate per family, validate on holdout. |
| `desk validate run --strategy-id ID` | Holdout validation for one registered strategy. |
| `desk paper init` / `step` / `status` / `run` | Simulated trading only; uses validated strategies. |
| `desk notify test` | Check Telegram; records a dry-run message if credentials are not set. |
| `desk report daily` | Write the Markdown report from DuckDB. |
| `desk daily [--include-ml]` | Full daily pipeline and report. |
| `desk schedule --at 06:00 [--include-ml]` | Run the daily pipeline automatically at that UTC time. |
| `desk serve [--port 8000] [--paper-interval 300] [--schedule-at 06:00] [--include-ml]` | Read-only HTTP dashboard (`/`, `/api/status`, `/report`, `/healthz`) and continuous paper-trading loop; optional daily scheduler thread. |

Global options: `desk --data-dir PATH --report-dir PATH <command>`. Environment variables:
`DESK_DATA_DIR`, `DESK_REPORT_DIR`, `DESK_EXCHANGE` (default `okx`), `DESK_FUNDING_EXCHANGE`,
`DESK_SYMBOLS`, `DESK_TIMEFRAME`, `DESK_HISTORY_DAYS`, `DESK_FUNDING_DAYS`.

## Optional machine-learning signals

The default candidate grid stays the 52 rule baseline candidates. Add `--include-ml` to
`strategies generate`, `research run`, `daily`, `schedule`, or `serve` to add 1 optional
`ml_logistic` candidate: cost-aware L2 logistic regression on 23 causal features (NumPy
only, L2 penalty 10). It predicts whether the forward 12-bar return from the next open
clears a 50 bps cost hurdle (fees, slippage, impact, plus a small buffer), enters when the
probability is at least 0.50, and holds for 12 bars to match the label horizon.

- Cost-aware label: the label is 1 only when the forward return exceeds the round-trip
  cost hurdle. Hourly direction labels and per-bar exits churned against costs.
- Horizon-aligned holding: a signal holds for the label horizon instead of re-checking
  every hour, so turnover matches the predicted move.
- Training screen: walk-forward refits on strictly earlier training rows only.
- Holdout: one model is fitted on the training window only (labels that would end past the
train boundary are excluded), scored on the untouched holdout, and stored in `ml_models`.
- Same gates and paper eligibility: ML validations use the same gate list, fail/demote rules,
  and paper trading loads the frozen stored artifact without retraining. Missing, mismatched,
  or stale artifacts block orders.
- Comparison: when ML is enabled, the best eligible rule candidate and the best eligible ML
  candidate are each validated on the same holdout split; the report shows a Family column.
- Holdout reuse: each validation scores its chronological holdout once, but changing the
  model after seeing earlier holdout results reuses the same historical split. Treat such
  results as research evidence, not a fresh out-of-sample test.

## Deployment

`Dockerfile` builds a Python 3.12 image that runs `desk serve --include-ml --paper-interval 300 --paper-refresh-days 3` with
port `8000`, health check `/healthz`, data volume `/app/data`, and report volume
`/app/reports`. The `serve` command runs the continuous paper-trading loop every 300 seconds
and refreshes a 3-day public candle window before each cycle. Each cycle also regenerates the
daily report in `/app/reports` so `/report` stays current. The daily scheduler is off by
default (`DESK_SCHEDULE_AT=` is empty); set it to `HH:MM` to enable the daily pipeline too.
`/api/status` includes `latest_paper_cycle`: the latest validated-strategy signals, metrics
such as funding z-scores and ML probability, and risk block reasons.
See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for the Coolify, NPM, and DNS steps.

## Telegram notifications

By default messages are saved to the `notifications` table with status `dry_run`; nothing is
sent. To send real messages to your own chat, set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`
in your environment and run `uv run desk notify test`. The token is never stored in DuckDB,
printed, or included in error text. Live Telegram delivery was not verified during development
because no credentials were configured.

## Documentation

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the architecture, how each of the 10
components works, the DuckDB schema, look-ahead controls, risk limits, verification steps, and
limitations.

## Limitations

- Data defaults to public OKX spot candles/funding; other venues can be blocked or have gaps.
- Strategies are long-only spot and costs are simulated (15 bps fee, 5 bps slippage, capped
  square-root impact).
- News sentiment is a transparent lexicon baseline; public RSS feeds only expose recent items.
- Paper fills use public top-of-book quotes plus costs and are simulations, not real fills.
- Nothing here is financial advice, and no profitability is promised or implied.
