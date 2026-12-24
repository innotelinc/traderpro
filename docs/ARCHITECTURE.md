# Architecture and verification guide

This desk is a local, public-data-only research system for crypto spot markets. It turns
public exchange candles, public funding history, and public news feeds into recorded
experiments, out-of-sample validations, simulated paper trades, and a daily Markdown report.

**Hard safety boundary:** the research and paper paths never read exchange API keys, never call
account or order endpoints, never place real orders, and never present simulated or in-sample
results as real performance. Only `src/crypto_desk/safety.py` imports `ccxt`. The optional
TraderPro Terminal live gateway is a separate, explicitly gated Public.com (default) or Alpaca
REST path (section 11): it is locked unless server env gates, the real-money confirmation
checkbox, and an armed browser session allow it, and automation rules cannot call it. Both
adapters were tested with mocked HTTP only, not against funded accounts.

## 1. System map

```text
                 public OKX spot/funding  +  public RSS feeds  +  public tickers
                                      |
                         safety.PublicMarketClient (allowlist)
                                      |
        +-----------------------------+-------------------------------+
        |                             |                               |
  data/ (candles, funding,      news/ (RSS, lexicon,          anomalies/ (volume,
  tickers, quality checks)      sentiment buckets)             funding robust z)
        |                             |                               |
        +-----------------------------+-------------------------------+
                                      |
                              DuckDB (data/desk.duckdb)
                                      |
        +-----------------------------+-------------------------------+
        |                             |                               |
  strategies/ (6 rule templates, research.py + validation/     risk/ (independent
  52 baseline candidates +       (train select, holdout,          limits, kill switch,
  optional ML generator)         independent simulator)           decisions persisted)
        |                             |                               |
        +-----------------------------+-------------------------------+
                                      |
                        paper/ (simulated broker + trader)
                                      |
              notify/ (Telegram or dry-run outbox)  reports/ (daily Markdown)
                                      |
        pipeline.py + cli.py (`desk`) + web.py (terminal at /, classic desk at /classic)
```

Module layout:

| Path | Role |
| --- | --- |
| `src/crypto_desk/safety.py` | Sole `ccxt` boundary. `PublicMarketClient` exposes only an allowlist of public read methods and strips all credentials. |
| `src/crypto_desk/config.py` | Symbols, exchange, history, costs, validation thresholds, paper account defaults, env overrides. |
| `src/crypto_desk/db.py` | DuckDB schema, persistent connection, bulk upserts/inserts, nested sessions. |
| `src/crypto_desk/datasets.py` | Loads causal feature frames (candles + funding + sentiment merged on availability time). |
| `src/crypto_desk/data/` | Market data client, quality checks, ingest/verify service. |
| `src/crypto_desk/anomalies/` | Robust causal volume and funding anomaly detection. |
| `src/crypto_desk/news/` | RSS parsing, lexicon sentiment, causal bucket rebuild. |
| `src/crypto_desk/strategies/` | Causal features, strategy spec, six rule templates, optional cost-aware `ml.py` logistic generator, generator, registry. |
| `src/crypto_desk/backtest/` | Vectorized engine, cost model, performance metrics, experiment persistence. |
| `src/crypto_desk/validation/` | Chronological split, explicit gates, separately coded event-driven simulator, holdout validator. |
| `src/crypto_desk/risk/` | Independent risk policy, manager (pure calculator), persistence helpers. |
| `src/crypto_desk/paper/` | Simulated broker and paper trader using only validated strategies. |
| `src/crypto_desk/notify/` | Telegram notifier with local dry-run outbox. |
| `src/crypto_desk/reports/` | Daily report generator. |
| `src/crypto_desk/pipeline.py` | Daily orchestration and UTC scheduler helpers. |
| `src/crypto_desk/web.py` | Stdlib HTTP server: TraderPro Terminal at `/`, legacy dashboard at `/classic`, `/api/status`, `/report`, `/healthz`, and `/api/terminal/*` JSON routes with token/loopback write gates. |
| `src/crypto_desk/terminal/` | Terminal backend: `universe.py`, `indicators.py`, `providers.py`, `options.py`, `features.py`, `sniper.py`, `automation.py`, `ticket.py`, `ticket_ops.py` (protections, order journal, order sync), `live.py`, `live_sync.py` (read-only reconciliation), `live_analysis.py` (account and option affordability), `allocation.py`, `research_lab.py`, `research_promotion.py`, `api.py`, and static UI (`static/index.html`, `app.css`, JS modules). |
| `src/crypto_desk/cli.py` | `desk` command line interface (including `serve`). |

## 2. Component by component

### Component 1 - Historical and real-time market data

- `data/client.py`: `MarketDataClient` paginates public OHLCV history, keeps only **fully closed**
  bars (`open_ts + timeframe <= now`), deduplicates sorted timestamps, reads settled public
  funding history for the mapped linear swap (for example `BTC/USDT` -> `BTC/USDT:USDT`), and
  validates live tickers (`0 < bid <= ask`, `last > 0`). If the venue omits quote volume it is
  derived as base volume x close and labelled as derived in the report. If OHLCV pagination
  reaches `max_calls` before the requested range ends, it raises `MarketDataError` instead of
  silently truncating history.
- `data/quality.py` runs checks (duplicates, monotonic time, gap count, OHLC consistency,
  non-positive volume, coverage) and records them in `data_quality`; each ingest writes
  `ingestion_runs`.
- Defaults: OKX public spot, symbols `BTC/USDT`, `ETH/USDT`, `SOL/USDT`, timeframe `1h`,
  90 days of candles, 120 days of funding. Binance and Bybit were geo-blocked on the
  development network; other venues can be selected with `DESK_EXCHANGE` if their CCXT public
  endpoints work and the funding symbol mapping is checked.
- Verify:
  - `uv run desk data fetch`
  - `uv run desk data verify` refetches recent closed bars from the public exchange and
    compares them field by field with DuckDB (non-zero exit on mismatch).
  - `uv run desk data quality`
  - `RUN_NETWORK_TESTS=1 uv run pytest tests/test_network.py` (live OKX check).

### Component 2 - Funding and volume anomaly detection

- `anomalies/volume.py` and `anomalies/funding.py` compute a causal robust z-score against
  strictly prior observations only: volume on log quote volume with a 168-bar window (48 minimum
  observations, threshold 3.5); funding with a 90-settlement window (21 minimum, threshold 3.0).
  A median/MAD scale is used, and the direction (`spike`/`drop`, `high`/`low`) is recorded.
- `available_at` is the bar close for volume and the settlement timestamp for funding, so a
  downstream strategy can only use the signal once it was actually knowable.
- Each detection run recomputes and replaces the stored rows for that detector method, exchange, and
  symbol, so repeated runs are idempotent and results stay traceable to a method name and params.
- Verify: `uv run desk anomalies detect`, `uv run desk anomalies list --kind funding`, and
  `uv run pytest tests/test_anomalies.py` (causality, thresholds, min history, reproducibility).

### Component 3 - News and sentiment analysis

- `news/feeds.py` downloads public RSS/Atom feeds with the standard library (`urllib` and
  `xml.etree`), strips HTML, and parses dates. Default feeds: Cointelegraph, Decrypt,
  Bitcoin Magazine, The Block, and Investing.com crypto. CoinDesk returned HTTP 429 during
  development; CryptoCompare needs an API key and is not used.
- `news/sentiment.py` is a transparent finance/crypto lexicon scored on headline and summary
  in `[-1, 1]` with local negation handling; labels use a +/-0.15 threshold. It is a baseline,
  not a language model.
- Articles deduplicate by URL with `INSERT OR IGNORE`, so the first fetch time is preserved.
  Hourly `sentiment_buckets` are rebuilt causally and carry `available_at =
  max(published_at, first fetched_at)`.
- Verify: `uv run desk news fetch`, `uv run desk news list`, and
  `uv run pytest tests/test_news.py` (lexicon, negation, dedupe, first-fetch causality).

### Component 4 - Automated strategy generation

- `strategies/templates.py` defines six long-only templates and their bounded parameter grids:
  `ma_cross` (12), `donchian` (12), `rsi` (8), `volume` (8), `funding` (8), `sentiment` (4) =
  **52 candidates** in total. These rule templates stay the default baseline.
- Optional ML: `--include-ml` adds 1 `ml_logistic` candidate (`horizon` 12,
  `prob_threshold` 0.50) from `strategies/ml.py`, for 53 candidates total. The model is
  cost-aware L2 logistic regression in pure NumPy (L2 penalty 10) on 23 causal features,
  fitted deterministically. Its label is 1 only when the next-open-to-close return over the
  horizon beats a 50 bps round-trip cost hurdle, and a signal holds for the label horizon
  to avoid hourly churn.
- `strategies/generator.py` enumerates the grid, shuffles deterministically with a seed, and
  registers candidates. Each spec has a deterministic ID derived from its canonical template
  and parameters. Every generation run writes a `generation` experiment; existing rows keep
  their validation status when generation is repeated.
- `strategies/features.py` builds causal features (rolling windows, z-scores, funding and
  sentiment merges on `available_at <= bar close`). `datasets.py` fingerprints frames for
  experiment traceability.
- Verify: `uv run desk strategies generate`, `uv run desk strategies list`, and
  `uv run pytest tests/test_strategies.py tests/test_anomalies.py` (causal features, no
  look-ahead mutation, deterministic IDs).

### Component 5 - Historical backtesting

- `backtest/engine.py` is a vectorized long-only spot simulator. Signals are decided at bar
  close and executed at the **next bar open**; the risk layer sizes each target; a 1% weight
  tolerance limits churn. Trades and fees are simulated with a full ledger of fills, fees,
  slippage, and equity.
- `backtest/costs.py` models realistic costs: **15 bps taker fee** (matching OKX public fee
  metadata), **5 bps base slippage**, and square-root market impact with coefficient **25 bps**
  capped at **100 bps**, using the previous bar's dollar volume. Buy-and-hold benchmark is
  cost-adjusted.
- `backtest/metrics.py` reports total return, CAGR, Sharpe, Sortino, max drawdown, Calmar,
  volatility, hit rate, profit factor, closed trades, turnover, exposure, fees, slippage, and
  benchmark return.
- `backtest/store.py` writes each run to `experiments`, `backtest_results`, `equity_curves`,
  and `trades`. Every run is identified by experiment ID, dataset fingerprint, config, and code
  version.
- Verify: `uv run desk backtest run --strategy-id <ID>` (clearly labelled in-sample only), then
  inspect with `uv run desk status` and `uv run pytest tests/test_backtest.py` (next-open
  execution, cost formulas, circuit breakers, deterministic metrics).

### Component 6 - Independent strategy validation

- `validation/validator.py`: one chronological split per symbol (30% holdout, at least 300
  training bars and 200 holdout bars). A single candidate is selected on training metrics
  only after a minimum of 5 closed training trades. The holdout is scored once, starting flat.
- `validation/independent_engine.py` is a separately coded, event-driven simulator used as a
  cross-check. The vectorized and independent results must agree within `1e-9` relative
  tolerance (final equity, return, drawdown, fees, closed-trade count).
- `validation/gates.py`: all gates must pass for `passed = true`: sufficient holdout bars,
  independent engine match, at least 3 closed out-of-sample trades, positive return after
  costs, Sharpe >= 0.5, max drawdown <= 20%, and return above the cost-adjusted buy-and-hold
  benchmark. A failed validation never marks a strategy validated.
- A failed validation revokes an earlier `validated` status (sets it to `not_validated`), so
  stale passes cannot survive a later failure. Eligible paper strategies must have a current
  registry status of `validated` and their most recent validation for the matching symbol,
  exchange, and timeframe must have passed.
- ML validation: the training screen uses walk-forward refits on strictly earlier training
  rows (`train_signals`). The holdout uses one frozen model fitted on the training window only
  (`holdout_signals`): labels use next-open entry and `horizon`-bar exit, and labels whose exit
  bar is past the training window are excluded. `trained_end_ts` is the last training feature
  bar and `label_end_ts` is the close time of the last label exit bar; the model must have
  `trained_end_ts < first_holdout_ts` and `label_end_ts <= first_holdout_ts`. The fitted
  artifact is stored in `ml_models` with the training dataset fingerprint, linked from the
  holdout experiment config and validation `metrics_json`. ML candidates go through the
  identical gate list, pass/fail logic, and status demotion.
- Two-family comparison: when ML is enabled, `research.py` selects the best eligible rule
  candidate and the best eligible ML candidate separately on training metrics, then validates
  both on the same holdout split. The report compares Rule and ML rows side by side.
- `research.py` records the generation, every training screen run, the selected holdout
  experiment(s), and a compact `research_run` summary experiment.
- Verify: `uv run desk research run [--include-ml]` or `uv run desk validate run --strategy-id <ID>`,
  then `uv run desk status`; `uv run pytest tests/test_validation.py` (split logic, gate
  failures, untouched holdout, engine parity, no candidate leakage).

### Component 7 - Portfolio risk management

- `risk/policy.py` and `risk/manager.py` are a pure calculator over explicit account state and
  import no strategy, backtest, or broker code. Callers persist every decision
  (`risk_decisions`) and risk event (`risk_events`).
- Policy defaults: max 25% per symbol, max 75% gross exposure, at least 20% cash, 20% annual
  volatility target with per-asset vol scaling (floored at 5%, fallback 80%), max 15% drawdown
  kill switch (latching), max 3% daily loss (flatten and block new entries for that UTC day),
  max 25% equity notional increase per step, quote age limit 120 s, bar age limit 5400 s.
- Full reductions are always allowed; stale quotes or bars block all orders; invalid equity
  blocks all orders. Once latched, the drawdown kill switch approves liquidation only; clearing it
  requires an explicit new risk state for the account, not an automatic retry.
- Verify: `uv run desk paper status` / `uv run desk report daily` (risk section), and
  `uv run pytest tests/test_risk.py` (vol targeting, limits, order ramp, staleness, daily-loss
  reset, latching kill switch).

### Component 8 - Paper trading simulation

- `paper/broker.py` simulates fills only. Buys fill at the public ask, sells at the public bid,
  with the same fee/slippage/impact model; no exchange order method exists in the broker.
- `paper/trader.py` starts only from strategies whose current status is `validated` and whose
  latest validation for the matching symbol, exchange, and timeframe passed (highest holdout
  Sharpe when several qualify). An old passing row is ignored after a newer failure or a
  demotion. Open positions keep their stored strategy so exits still work, and new entries
  never use an unvalidated strategy. Positions are marked at mid, sized through the
  independent risk manager, and paper accounts, positions, orders, fills, realized trades,
  equity snapshots, and risk decisions are recorded. A cycle aborts if a held symbol has no
  fresh public ticker; the trader respects the 1% rebalance tolerance and $5 minimum notional,
  and executes risk-approved liquidation when the kill switch latches.
- ML paper eligibility: a validated ML strategy must resolve the frozen `ml_models` artifact
  referenced by its latest validation; an open position may use the latest stored artifact.
  The artifact must match strategy/symbol/exchange/timeframe, model type, code version,
  feature schema, parameter shapes, hyperparameters, and validation split, and its data hash
  must be present. `trained_end_ts` must be strictly before the latest bar, `label_end_ts` must
  not be after the latest bar, and labels must not reach past the validation split. Missing,
  mismatched, malformed, or stale artifacts produce an error in the cycle signals and block
  orders. Paper trading never retrains on holdout or live rows.
- `desk paper run` refreshes the last 3 days of public candles and funding before each cycle
  (`--refresh-days N`, or `--no-refresh` to rely on previously stored data), so the bar-age
  guard keeps receiving new closed bars during a long-running paper session.
- Paper prices come from public top-of-book quotes plus the latest closed bar for impact
  reference. This is an approximation of fills and is labelled simulated everywhere.
- Verify: `uv run desk paper init`, `uv run desk paper step`, `uv run desk paper status`,
  `uv run desk paper run --interval 300`, and `uv run pytest tests/test_paper.py`.

### Component 9 - Telegram notifications

- `notify/telegram.py` sends plain-text messages through the Telegram Bot API using only
  `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` from the environment. Without both variables it
  records the message in the local `notifications` table as `dry_run` instead of sending.
- Messages are truncated to 4000 characters; the token is never written to DuckDB, printed, or
  included in error text. Paper fills and the daily report use the same notifier.
- Verify: `uv run desk notify test` (dry-run by default), `uv run pytest tests/test_notify.py`
  (dry-run outbox, truncation, injected transport success/failure, secret-safe errors).
- Live Telegram delivery requires your own bot token and chat ID and was **not** verified here
  because no credentials were configured. Set both variables and run `uv run desk notify test`
  to check; a failed send is recorded with status `failed`.

### Component 10 - Automated daily research reports

- `pipeline.py` runs: public data fetch -> anomaly detection -> news/sentiment ingest ->
  research (generate, train screen, holdout validation) -> paper step -> daily report ->
  notification. Data or paper step failures are captured in the run summary and recorded
  errors; the report is still written so the state stays visible.
- `reports/daily.py` writes `reports/daily_<YYYY-MM-DD>.md` from DuckDB only, filtered by a
  data cutoff, and records a `report_runs` row. The cutoff is applied to candles, funding,
  tickers, anomalies, news, strategies, experiments, validations, the paper account, equity
  snapshots, positions, orders, fills, realized trades, and risk rows, so a backdated report
  does not show records created after its cutoff. Sections: executive summary, market data
  with provenance, anomalies, news and sentiment, strategy research and validation, paper
  trading, risk controls, and method/limitations/safety. Empty sections say so explicitly;
  missing values render as `n/a`.
- `desk daily [--include-ml]` runs the pipeline once. `desk schedule --at 06:00` blocks and
  runs it each day at the chosen UTC time (`next_run_utc_ms` handles day rollover); an OS task
  scheduler can call `desk daily` instead. `desk serve` starts the read-only HTTP dashboard
  and, with `--schedule-at`, runs the same scheduler in a background thread (used by the
  Dockerfile). The dashboard exposes `/healthz`, `/api/status`, `/report`, and `/`.
- Verify: `uv run desk daily`, open `reports/daily_<date>.md`, check `uv run desk status` and
  the `report_runs` table; `uv run pytest tests/test_reports.py tests/test_cli_pipeline.py`
  (empty sections, populated sections, cutoff hiding future rows, pipeline order, error
  capture, dry-run notification, CLI commands).

### Component 11 - TraderPro Terminal (multi-asset UI, Sniper, automation, paper ticket, gated live)

- Static UI (`terminal/static/`): one dark single-page app served at `/`, `/terminal`, and `/app`.
  Modular scripts (`terminal-base.js`, `terminal-charts.js`, `terminal-market.js`,
  `terminal-desk.js`, `terminal-automation.js`, `terminal-portfolio.js`, `terminal-risk.js`,
  `terminal-ops.js`, `app.js`) share `window.TP`; CSP allows same-origin scripts and styles only.
  Views: Overview, Sniper, Markets, Options, Automation, Portfolio, Risk, Research, Connections.
  Markets has any-ticker search with a result list; Portfolio has the combined paper topline and
  ticket close/cancel buttons.
  The legacy dashboard stays at `/classic`.
- Public data (`terminal/providers.py`): OKX public REST for crypto spot quotes, closed candles,
  crypto option instruments/tickers/summary and index price; Yahoo Finance chart for US
  stock/ETF candles, quote fallback, and (with a cookie/crumb session) an option-chain fallback;
  MarketData.app free public endpoints for stock/ETF quotes, option expirations, and chains.
  `search_symbols` combines curated crypto matches, Yahoo Finance `/v1/finance/search` for any
  US stock/ETF ticker or company name, and a direct valid-ticker fallback; `GET
  /api/terminal/quote` looks up any valid stock/ETF ticker directly. OCC symbols are parsed by
  `universe.parse_option_occ` and route to the options desk with underlying and expiry.
  When MarketData.app rejects a stock option symbol (HTTP 401 on the free tier for several
  tickers), the chain uses Yahoo Finance; Yahoo has no greeks, so skew falls back to OTM
  implied volatility, and IVs on contracts without a valid bid/ask are ignored (Yahoo often
  returns zero bids and placeholder IVs outside US market hours). Responses are cached briefly
  (15 s quotes, 180 s charts, 90 s options) and feed errors are shown. No keys are read or stored.
- Sniper (`terminal/sniper.py`, `indicators.py`): causal SMA20/SMA50, Wilder RSI(14), simple ATR,
  volume ratio, and prior 20-bar structure. Scores trend, momentum, volume, structure, spread,
  and volatility (0-100; A+ >=85, A >=75, B >=65, C >=55). Stops and targets use 1.5/3.0 ATR
  (R/R 2.0); size uses risk % of plan equity capped at 25% notional. Option underlyings add a
  descriptive overlay (Long Call, Long Put, Bull Call Spread, Bear Put Spread) from ATM IV and
  chain metrics; plan levels stay underlying-price levels. Scans and candidates persist in
  `terminal_scans` and `sniper_candidates`; public data only, no orders.
- Options (`terminal/options.py`): stock chain arrays from MarketData.app (Yahoo Finance
  fallback without greeks) and the OKX crypto chain joined by `instId` using OKX `stk` for
  strike and `markVol` for IV. Summaries include the selected expiry, a list of available
  expirations (epoch ms, up to 24), ATM IV, 25-delta skew (or OTM 2-8% skew when delta is
  unavailable), PCR (open interest when present, else volume), max pain, expected move,
  near-the-money contracts with available greeks (each with its expiration), and descriptive
  tags. `GET /api/terminal/options?underlying=...&expiration=YYYY-MM-DD` selects an expiry and
  accepts any valid US stock ticker, BTC-USD/ETH-USD, or an OCC option symbol; the Options view
  has a free text underlying input with preset datalist suggestions and an expiry picker filled
  from the `expirations` list. Expiry dates display in UTC (`fmtDateUTC`): stock `expirations`
  entries are midnight UTC and contract expirations are UTC instants on the expiry date, so
  local-time formatting showed the previous day west of UTC.
  Crypto selects the OKX expiry whose UTC date matches, else the nearest active expiry;
  malformed dates return HTTP 400.
  Crypto option open interest is not in the public summary feed, so crypto PCR uses volume.
- Automation (`terminal/automation.py`): rules live in `automation_rules`; runs are appended to
  `automation_runs`. Kinds: `sniper_scan`, `options_scan`, `paper_cycle`, `daily_report`.
  Defaults seeded when the table is empty: enabled "Sniper scan - all markets" (300 s, Telegram
  alert on grade >= A when notify is enabled), enabled "Sniper paper execution" (900 s, action
  `paper_ticket` with caps: min grade A, max $250 all-in per order, 1 order/run, 2 orders/day,
  LONG spot crypto/stocks/ETFs only), plus three disabled rules (options review, paper cycle,
  report refresh). If an existing database has the original four default rule names and no
  `paper_ticket` rule, startup adds "Sniper paper execution" once without resetting other rules.
  The `paper_ticket` action is allowed only on `sniper_scan` rules. `_clean_paper_caps` is the
  single owner of defaults and clamps: `paper_min_grade` (A+/A/B/C),
  `paper_max_orders_per_run` (1-5), `paper_max_order_notional` (10-10,000 USD, all-in notional
  plus fee), and `paper_max_orders_per_day` (1-20 per rule). A server ceiling applies across all
  rules: 20 automation orders and $5,000 all-in debit per UTC day (`GLOBAL_PAPER_MAX_ORDERS_PER_DAY`,
  `GLOBAL_PAPER_MAX_DEBIT_PER_DAY`). Each run sorts eligible LONG candidates by score, skips
  option ideas, shorts, low grades, and candidates over a cap, then under `_TICKET_LOCK`
  re-checks the per-rule and server daily caps and sizes the order so notional plus fee fits the
  lower of the per-order cap and remaining daily debit. `ticket.automation_orders_since` counts
  automation-origin rows and all-in debit from `ticket_orders.meta_json` (per rule or global).
  Automated orders require a valid bid/ask spread and a fresh quote (`quote_freshness`: crypto
  max age 120 s, US stocks/ETFs 1800 s) so stale or closed-market quotes are skipped. Orders
  are submitted through `ticket.submit_ticket_order` with
  `origin={type: automation, rule_id, rule_name}`, `max_all_in`, and the spread/freshness
  policy; the ticket's own cash, minimum notional, and 25% equity checks still apply, and the
  ticket re-checks the cap at preview time inside its ledger lock. Order failures are recorded
  as skipped with a reason. The loop runs inside `desk serve` every 10 s, picks due rules, and
  skips a rule already running. Rules can scan, review options, run paper cycles, refresh
  reports, place simulated ticket orders, and notify; they cannot submit live orders.
  `--no-automation` disables the loop.
- Correlation monitor (`terminal/correlation.py`): `GET /api/terminal/correlation` reads the
  first up to 6 watchlist symbols, fetches public daily candles (OKX for crypto, Yahoo/MarketData
  for stocks/ETFs), and computes trailing log-return correlations and annualized volatility
  using the last 45 returns (at least 10 required). It returns a JSON matrix, average
  correlation, pairs at or above 0.80, per-symbol feed errors (blank rows, never fake values),
  and a descriptive-only note. The Risk view renders the matrix and overlap chips. No orders or
  live data are changed.
- Sim order ticket (`terminal/ticket.py`, with `terminal/ticket_ops.py` for protections, order
  journal, and order sync): separate `sim-ticket` account ($100k). Market orders
  fill at ask (buy) or bid (sell) with configured costs (crypto: desk cost config; stocks/ETFs:
  0 bps fee, 2 bps slippage, square-root impact 5 bps coefficient capped at 30 bps). Marketable
  limits fill at top of book capped by the limit; resting limits are recorded `open`, fill on
  order sync when the public quote crosses the limit, and can be cancelled with
  `cancel_ticket_order` (only `open` orders). Ticket protections (per-symbol cooldown after a
  losing close, losing-close lock, daily loss lock) default on and can be disabled or tuned with
  `DESK_TICKET_PROTECTIONS`, `DESK_TICKET_COOLDOWN_MINUTES`,
  `DESK_TICKET_MAX_LOSING_CLOSES_PER_DAY`, and `DESK_TICKET_DAILY_LOSS_PCT`.
  `close_ticket_position` submits a full-quantity simulated market sell through the same preview
  and fill path. `ticket_portfolio` marks open positions at public quotes (cost-basis fallback
  when no provider or quote is available) and returns `positions_value`, `equity`, `exposure`,
  and `unrealized_pnl`; the Portfolio view shows a combined strategy + ticket topline (equity,
  cash, exposure, open positions) and the Overview KPI strip shows the same combined equity,
  exposure, and cash split. Both refresh after fills, cancels, and closes and on 20-30 s polling
  while visible. Checks:
  cash, 25% max notional, $5 minimum notional, no oversell/no shorting, and
  public price. Buy fees are added to position cost basis so realized PnL and cash reconcile on a
  round trip. `submit_ticket_order(...)` wraps preview, checks, fill, and ledger writes in one
  module lock (`_LEDGER_LOCK`) so manual and automated orders cannot race cash or positions. It
  accepts `origin=...` (stored in `meta_json`), `max_all_in`, `require_spread`, and
  `max_quote_age_seconds`; preview adds `automation_cap`, `spread_data`, and `quote_freshness`
  checks. `automation_orders_since` owns counting automation-origin orders and debit for daily
  caps. Ledger tables: `ticket_accounts`, `ticket_positions`, `ticket_orders`.
- Live gateway (`terminal/live.py`): gated limit-only gateway for Public.com (default) and
  optional Alpaca. Public.com exchanges `PUBLIC_API_SECRET` for a short-lived bearer token on the
  server (cached in memory, retried once on HTTP 401), resolves the brokerage account
  (`PUBLIC_ACCOUNT_ID` optional), and sends single-leg stock/ETF, OCC option (with
  `openCloseIndicator`), and crypto limit DAY orders to `/userapigateway/trading/{accountId}/order`.
  Alpaca stays available with `ALPACA_API_KEY`, `ALPACA_API_SECRET`, and `ALPACA_ENV=paper|live`;
  pick a broker with `DESK_LIVE_BROKER=public|alpaca`. Both require
  `DESK_LIVE_TRADING=I_UNDERSTAND_REAL_ORDERS` and an in-memory armed session (`ARM LIVE
  TRADING`, 900 s TTL, reset on restart). Real-money sessions also require the explicit
  real-money confirmation checkbox at unlock (`confirm_real_money=true` on `/live/arm`) and on
  every order (`confirm_real_money=true`), enforced server-side. Symbols are validated and a
  server-side notional cap applies per order (`DESK_LIVE_MAX_NOTIONAL`, default 5000 USD, options
  use a 100x multiplier). The **Unlock live trading** button in the topbar and Connections opens
  the confirmation dialog; the live ticket uses a second confirmation checkbox for real-money
  orders. Every armed attempt is written to `execution_audit` with the broker name, including
  validation rejections and broker failures. No endpoint returns credentials, tokens, or account
  ids. The Public.com adapter is verified against the live account with read-only snapshots and
  connection tests; the Alpaca adapter is tested with mocked transport only. Automation modules
  never import this module.
- Research Lab promotion (`terminal/research_lab.py`, `research_promotion.py`): `run_research_lab` builds causal close-based features, keeps the 70/30 holdout headline, and adds up to four expanding walk-forward folds (minimum 24 train, 5 test rows). Explicit `fee_bps` (default 10) and `slippage_bps` (default 5) are charged on every position change; `cost_bps` is accepted as the total when supplied for compatibility. Each learned model and the tabular Q-learning agent reports holdout metrics, walk-forward metrics, per-fold detail, fees/slippage paid, and gates: `learned_model` (not the constant baseline), `holdout_positive`, `holdout_trades >= 1`, `holdout_drawdown <= 25%`, `walk_forward_positive`, and `walk_forward_trades >= 1`. `POST /api/terminal/research/promote` re-runs the lab server-side, refuses any model that fails a gate, and writes a deterministic `research_lab` strategy (`params` holds the artifact/Q-table, costs, holdout/walk-forward metrics, and gates), a passing validation linked to an experiment, and a capped `paper_cycle` automation rule (`paper_max_orders_per_run=1`, `paper_max_order_notional=250`, `paper_max_orders_per_day=2`, `source_strategy_id`). The rule stays disabled if the promoted symbol/timeframe is not paper-ready; no live broker path is called. `PaperTrader` supports the `research_lab` template by recomputing causal features from closes and applying the saved artifact/Q-table, signals only after feature warmup, and matches the lab's tie behavior (flat on equal Q-values). The promo rule passes `strategy_id` and `max_orders_per_day` into `PaperTrader.step`, so the promoted rule selects only its bound validated strategy, does not touch positions held by other strategies, and enforces per-run, per-order, and per-day paper caps. The last training row is purged before holdout and walk-forward fits so next-bar labels never use a holdout/test close. Stock/ETF promotions are stored as paper strategies with a paused rule and an explicit reason, because the paper cycle currently trades OKX crypto only. The Research view shows fee/slippage inputs, holdout and walk-forward tables, gate details, and Promote buttons only for passing models.
- Live reconciliation (`terminal/live_sync.py`): `desk serve` starts a background read-only loop (default 60 s, stale after 180 s) that calls the gateway's account snapshot, persists bounded `live_sync_snapshots` rows, and records new observations in `live_order_events`. `PublicComGateway.account_snapshot` normalizes Public.com portfolio `orders` and `fills`; missing order status is treated as open. Drift warnings cover broker open orders/fills not present in `execution_audit` or earlier sync observations (first appearance raises once), recent submitted terminal orders missing from the broker snapshot, and position/cash changes without a new fill or open-order change. Failed reads keep the last good snapshot visible with a credential-health warning and record a failed `live_checks` row. Sync now is read-only (`POST /api/terminal/live/reconcile`), and the Live/Portfolio cards show badge state, credential health, cash/buying power/equity, synced records, warnings, open orders, and fills.
- Live limits and option affordability (`terminal/live.py`, `live_analysis.py`): env limits are `DESK_LIVE_DAILY_MAX_NOTIONAL` (5000), `DESK_LIVE_MAX_ORDERS_PER_DAY` (10), `DESK_LIVE_SYMBOL_COOLDOWN_SECONDS` (120), `DESK_LIVE_OPTIONS_MAX_LOSS` (500), and `DESK_LIVE_OPTIONS_MAX_CONTRACTS` (10), exposed in readiness as `live_limits`. Guarded ticket checks reject undefined-risk short single-leg option opens, non-whole contracts, expired OCC symbols, and long option max loss above the cap; daily notional/order counts and symbol cooldown come from submitted and outcome-unknown `execution_audit` rows in the current execution mode (so Alpaca paper orders do not consume real-money caps). `analyze_live_account` accepts option contracts plus the max-loss cap and returns premium per share and per 100x contract, breakeven, max loss, expiry/DTE, contracts affordable within the usable budget, live-ticket eligibility (OCC), and a reason. Only OCC-eligible contracts count as fitting; non-OCC crypto contracts are marked informational only. The API gathers chains for up to three watchlist underlyings (crypto mapped to `BASE-USD`) and the Live view pre-fills a buy-to-open guarded option ticket from eligible rows.
- Write protection (`web.py`): `/api/terminal/*` writes need `X-Desk-Token` matching
  `DESK_ADMIN_TOKEN`, or (when no token is set) a direct loopback request without forwarding
  headers. `/api/terminal/ticket/preview` is allowed without write access. Reads are rate-limited
  to 300/min per IP and writes to 60/min; JSON bodies are capped at 64 KB. `mode` stays
  `research_and_paper_only` for compatibility while safety text describes the gated live path.
- Feature map (`terminal/features.py`): 14 entries covering the requested repositories; feature
  adaptations only, no third-party code copied. `innotelinc/cashflow` is adapted from the real
  repository: Public.com routing, real-money confirmation, quote-quality flags, wheel planner
  (cash-secured puts and covered calls from US option chains with OI 50+, delta, and spread
  gates), and the two-book paper cashflow ledger. All entries have adapted features and none
  claims full parity. `partial` marks the thin adaptations (TradeMaster, QuantDinger,
  Stock-Prediction-Models, worldmonitor), each with a scope-only label and stated limits.
- Verify: `uv run pytest tests/test_terminal.py tests/test_terminal_web.py tests/test_options_quality.py
  tests/test_ops_features.py tests/test_public_live.py` (offline: indicators, Sniper scan persistence including the
  all-markets scope, OKX `stk` chain parsing and expiry selection, stock and Yahoo chain
  analytics plus Yahoo fallback, quote-quality levels and wheel planner math/gates, automation
  lifecycle, capped paper ticket execution with per-run, per-rule, and server caps plus origin
  counts, stale and unquoted stock skip checks, default-rule upgrade seeding, ticket
  fill/rest/oversell checks, Public.com and Alpaca live gates, token cache, 401 retry, request
  payloads, real-money confirmation, and audit with fake transport, web auth gates, valid-JSON
  check, options expiry API validation, static assets). Run the offline UI browser check before
  deploy: `node scripts/browser_check.mjs` (Options expiry picker, Automation paper-order form
  layout at 1440 px and 400 px, admin token wrong/accept/write flow, no uncaught JS errors). A
  live probe used OKX, Yahoo Finance, and MarketData.app public endpoints.

## 3. Data model (DuckDB)

| Area | Tables |
| --- | --- |
| Market data | `candles`, `funding_rates`, `tickers`, `ingestion_runs`, `data_quality` |
| Research inputs | `anomalies`, `news_articles`, `sentiment_buckets` |
| Strategies and experiments | `strategies`, `experiments`, `backtest_results`, `equity_curves`, `trades`, `validations`, `ml_models` |
| Risk | `risk_decisions`, `risk_events` |
| Paper trading | `paper_accounts`, `paper_positions`, `paper_orders`, `paper_fills`, `paper_trades`, `paper_equity` |
| Outputs | `notifications`, `report_runs` |
| Terminal | `terminal_scans`, `sniper_candidates`, `automation_rules`, `automation_runs`, `watchlist`, `ticket_accounts`, `ticket_positions`, `ticket_orders`, `execution_audit`, `live_checks` |
| Live reconciliation and promotion | `live_sync_snapshots`, `live_order_events`, `research_promotions` |

`experiments.kind` distinguishes `generation`, `train_selection`, `validation_holdout`,
`research_run`, `backtest` (exploratory in-sample), and `paper`. Experiments are append-only:
nothing updates historical training, validation, or paper records. Dataset fingerprints
(`datasets.frame_fingerprint`) cover price/volume/time columns plus merged `funding_rate`,
`news_sentiment`, and `news_count` inputs, and are stored with cost/risk configs for each run.

## 4. Look-ahead and honesty controls

- Only closed bars are stored; features at bar `i` use data through bar `i` close; trades
  execute at bar `i+1` open.
- Funding and sentiment are merged on availability timestamps, never event timestamps alone.
  News buckets only become usable after `max(published_at, first fetched_at)`.
- Holdout rows are never used for selection. Selection ranks candidates by training Sharpe
  after a minimum training trade count; the holdout is evaluated once, flat-start.
- ML causality: features come from the causal feature frame; labels for a fit use only bars
  whose exit is before the fit boundary; the training screen refits walk-forward; the holdout
  model trains once on the training window only; paper uses the frozen stored artifact and
  rejects artifacts whose training window reaches the latest bar.
- Costs are applied on every simulated trade, including the buy-and-hold benchmark.
- A strategy becomes `validated` only when every pre-declared gate passes; otherwise it is
  `not_validated`/`candidate` and paper trading ignores it.
- Report sections only show numbers read from DuckDB; if there is no data, the section says
  so. No result is hard-coded.

## 5. Setup and routine verification

```bash
uv sync --extra dev
uv run pytest                                  # offline suite (network tests skip)
RUN_NETWORK_TESTS=1 uv run pytest tests/test_network.py   # live public OKX check (Git Bash)
uv run desk init
uv run desk data fetch
uv run desk data verify
uv run desk news fetch
uv run desk anomalies detect
uv run desk daily                               # full pipeline (add --include-ml for ML comparison)
uv run desk serve --port 8000                    # terminal at http://127.0.0.1:8000/ (classic at /classic)
uv run desk status
uv run desk report daily
node scripts/browser_check.mjs                   # offline headless Chrome UI check before deploy
```

On PowerShell, set `$env:RUN_NETWORK_TESTS = "1"` before the live test. Without `uv`, use
`.venv/Scripts/python.exe -m pytest` and `-m crypto_desk.cli` on Windows, or
`.venv/bin/python` on POSIX.

Useful inspection queries (via Python or DuckDB CLI) include
`SELECT kind, COUNT(*) FROM experiments GROUP BY kind`, `SELECT * FROM validations`, and
`SELECT * FROM notifications ORDER BY created_at DESC`.

## 6. Configuration and limitations

Environment variables: `DESK_DATA_DIR` (default `data`), `DESK_REPORT_DIR` (default `reports`),
`DESK_EXCHANGE` (`okx`), `DESK_FUNDING_EXCHANGE` (`okx`), `DESK_SYMBOLS`,
`DESK_TIMEFRAME`, `DESK_HISTORY_DAYS`, `DESK_FUNDING_DAYS`, `TELEGRAM_BOT_TOKEN`,
`TELEGRAM_CHAT_ID`, `DESK_ADMIN_TOKEN`, `DESK_TICKET_PROTECTIONS`, `DESK_TICKET_COOLDOWN_MINUTES`,
`DESK_TICKET_MAX_LOSING_CLOSES_PER_DAY`, `DESK_TICKET_DAILY_LOSS_PCT`, `DESK_BIND_HOST`, `PORT`, `DESK_SCHEDULE_AT`,
`PUBLIC_API_SECRET` (or `PUBLIC_COM_API_SECRET`), `PUBLIC_ACCOUNT_ID`, `PUBLIC_API_BASE_URL`,
`ALPACA_API_KEY`, `ALPACA_API_SECRET`, `ALPACA_ENV`, `DESK_LIVE_BROKER`, `DESK_LIVE_TRADING`,
`DESK_LIVE_MAX_NOTIONAL`. The original research and paper paths read no exchange keys. Broker
credentials are read only by the gated live gateways and are never returned by the API, written
in audit rows, or written to DuckDB; Public.com bearer tokens stay in gateway memory only.

Known limits:

- Public OKX spot and linear-swap funding are the default venue; other venues may have gaps,
  geo-blocks, or different funding symbol conventions. `data verify` and `data quality` expose
  data problems instead of hiding them.
- Long-only spot research; funding and basis are inputs/signals, not directly traded
  instruments in the backtest.
- The sentiment model is a transparent lexicon baseline, not a trained language model. RSS
  feeds only expose recent items, so news history starts at the first fetch.
- Paper fills use public top-of-book bid/ask plus costs and the last closed bar's volume for
  impact; queue position, partial fills, and exchange outages are not modelled.
- The ML generator is a deliberately small, deterministic cost-aware logistic baseline, not a
  deep model; it is optional and must pass the same gates as rule templates to reach paper
  trading.
- A validation scores its chronological holdout once, but changing the model after seeing
  earlier holdout results reuses the same historical split per symbol. Treat such results as
  research evidence, not a fresh out-of-sample test.
- Backtest and validation results describe historical data with simulated costs. They are not
  predictions or financial advice. No claim of profitability is made.
- Paper paths have no exchange order methods and the paper broker writes only to DuckDB. The
  optionally configured live gateway (Public.com by default, Alpaca optional) is the only
  real-order path; it is locked by default, limit-only, needs real-money confirmation at unlock
  and order time, cannot be triggered by automation, and was tested with mocked HTTP only.
  Telegram live delivery needs your own credentials.
