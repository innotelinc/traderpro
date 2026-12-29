# TraderPro Terminal

A personal, public-data trading workstation in Python (stdlib HTTP, DuckDB, NumPy, Pandas, CCXT
for the original research feed). It combines the original crypto research desk with a new
multi-asset terminal for crypto spot, US stocks/ETFs, crypto options, and US stock options.

What it does:

- **TraderPro Terminal UI** at `/`: dark single-page app with Overview, Sniper, Markets,
  Options, Automation, Portfolio, Risk, Research, and Connections views. The old server-rendered
  dashboard stays at `/classic`.
- **Sniper scanner**: transparent rule-based grading for crypto spot, stocks/ETFs, and options
  underlyings (trend, RSI, ATR, volume, structure, spread, volatility). Each setup gets a grade
  (A+ to D), entry/stop/target plan, reward/risk, and position size.
- **Options desk**: chain analytics for OKX crypto options and MarketData.app/Yahoo US stock
  options for any US ticker (presets are suggestions only): expiry picker, ATM implied
  volatility, 25-delta skew, put/call ratios, max pain, expected move, near-the-money chain with
  greeks, cashflow-style quote-quality flags (freshness, spread, open interest), a compact wheel
  planner for US options, and descriptive tags.
- **Markets**: public preset quotes, symbol/company search for any US stock or ETF plus
  supported crypto, direct quote lookup, OCC option symbol routing, and candlestick charts
  (SMA20/SMA50, volume, RSI, ATR), watchlist with add/remove.
- **Automation**: DuckDB-stored rules (`sniper_scan`, `options_scan`, `paper_cycle`,
  `daily_report`) with a background scheduler, run history, Telegram alerts or dry-run outbox.
  Sniper rules can place simulated ticket orders under explicit caps (grade, all-in USD per
  order, orders per run, orders per day). Automation never sends live orders.
- **Portfolio & ticket**: combined paper-book topline (equity, cash, exposure, open positions)
  on Portfolio and the Overview headline KPIs across the strategy paper account and the separate
  simulated order ticket (`sim-ticket`, $100k) with market and marketable-limit fills at public
  top of book plus costs, live public marks, cashflow ledger, positions, realized and unrealized
  PnL, close-position button, and cancel-open-order button. Open views poll every 20-30 seconds
  so background paper and ticket fills update the topline without a manual refresh.
- **Risk**: policy limits, latest risk decision and checks, events, a position-size
  calculator, and a watchlist correlation monitor (trailing daily returns for up to 6
  symbols, annualized volatility, and high-overlap warnings).
- **Research**: holdout validations, strategy registry, experiments, global news pulse, and the
  latest Markdown report preview. The **Research Lab** runs causal 70/30 holdout tests plus
  expanding walk-forward folds with explicit fee and slippage bps on every position change.
  Every model shows holdout/walk-forward gates; only models that pass all gates can be promoted
  to a paper-only `research_lab` strategy, a passing validation, and a capped `paper_cycle`
  automation rule bound to that strategy (`source_strategy_id`) with per-run, per-order, and
  per-day paper caps enforced by the paper trader. Stock/ETF promotions are stored as paper
  strategies with a clearly paused rule because the paper cycle currently trades OKX crypto.
  Promotion re-runs the lab on the server and never sends live orders.
- **Live reconciliation (read-only)**: a background loop syncs Public.com positions, open
  orders, fills, cash, and credential health into the Live and Portfolio panels, with stale-data
  and drift warnings (unmanaged broker orders/fills, missing recent terminal orders, or
  position/cash changes without fills). The guarded ticket and reconciliation never share write
  access; Sync now is read-only.
- **Feature map**: adaptations inspired by 14 named open-source projects (see Connections).

**Safety:** public market data only. Paper trading is the default. The live gateway defaults
to Public.com (real money) and keeps Alpaca as an optional alternative. It stays locked unless
server env gates are set (`PUBLIC_API_SECRET` plus optional `PUBLIC_ACCOUNT_ID` for Public.com;
`ALPACA_API_KEY`, `ALPACA_API_SECRET`, `ALPACA_ENV` for Alpaca; `DESK_LIVE_BROKER=public|alpaca`
to choose; `DESK_LIVE_TRADING=I_UNDERSTAND_REAL_ORDERS`) **and** the operator uses the
**Unlock live trading** button and ticks the real-money confirmation checkbox (15-minute TTL;
no typed phrase). The topbar Paper/Live toggle switches the whole terminal between paper books
and the live account. Every real-money order needs a second explicit confirmation checkbox.
Order sizing keeps a 2% (minimum $0.25) buying-power buffer for broker initial requirements. Orders are limit-only with a server-side USD notional cap
(`DESK_LIVE_MAX_NOTIONAL`, default 5000; options use a 100x multiplier). Every armed attempt,
including validation rejections, is written to `execution_audit`. Automation rules cannot send
live orders. Both live adapters were tested with mocked HTTP only; they were never verified
against a funded account and no real order was placed during development. Only
`src/crypto_desk/safety.py` imports `ccxt` (public read methods only).

## Quick start

```bash
uv sync --extra dev
uv run desk init                 # create data/desk.duckdb and the paper account
uv run desk serve --port 8000    # TraderPro Terminal at http://127.0.0.1:8000/
```

On loopback without `DESK_ADMIN_TOKEN`, read and write actions work directly. Behind the reverse
proxy, set `DESK_ADMIN_TOKEN` on the server, open Connections in the terminal, and enter the same
token; the browser sends it as `X-Desk-Token` and keeps it in sessionStorage only.

Other useful commands: `uv run desk daily`, `uv run desk status`, `uv run desk paper status`,
`uv run desk report daily`. The report is written to `reports/daily_<YYYY-MM-DD>.md`; DuckDB data
lives in `data/desk.duckdb`.

Before deploy, run the offline UI browser check: `node scripts/browser_check.mjs`. It starts a
temporary local server with fake providers and drives headless Chrome through the Options expiry
picker, Automation form layout at 1440 px and 400 px, admin token flow, ticker/OCC search, ticket
topline/close/cancel, walk-forward lab with fee/slippage gates and paper promotion, Live/Portfolio
read-only reconciliation with drift warnings, option affordability prefill, and mobile layout at
400 px. It needs Node 22+ and Chrome or Edge. For a running deployment or local server, run the
read-only smoke gate: `python scripts/deploy_smoke.py --base-url https://trader.innotel.tech`.
It sends GET requests only and checks health, status, terminal summary, portfolio, read-only live
overview/reconciliation, research promotions, and the new static UI markers. GitHub Actions
(`.github/workflows/ci.yml`) runs tests, JS syntax checks, the browser check (in the
America/New_York time zone, so expiry dates must show their UTC date), a local deploy smoke, and
a Docker image build on every push/PR; a manual dispatch can run the same smoke against the
deployed URL.

Without `uv` on Windows: `.venv/Scripts/python.exe -m crypto_desk <command>`; on macOS/Linux:
`.venv/bin/python -m crypto_desk <command>`.

## Public data providers (no API keys)

| Provider | Used for | Notes |
| --- | --- | --- |
| OKX public REST | Crypto spot quotes, candles, crypto options instruments/tickers/summary, index price | Closed candles only; crypto option premiums are in the base coin; public option summary has no open interest, so crypto PCR uses volume. |
| Yahoo Finance chart and options | US stock/ETF candles, quote fallback, and option-chain fallback | Requires a browser User-Agent; uses a short-lived cookie and crumb for option chains. Quotes may be delayed. Outside US market hours, option bids and implied volatility can be zero or stale; the terminal hides unquoted IV. Yahoo does not provide greeks, so skew uses OTM implied volatility. |
| MarketData.app free tier | US stock/ETF quotes, option expirations, option chains | Free public tier may be delayed and returns HTTP 401 for some symbols (for example NVDA, SPY, TSLA, QQQ); stock option chains then fall back to Yahoo Finance. |

Public endpoints can be rate-limited or delayed. The terminal shows source labels, delayed flags,
and recent feed errors instead of hiding them.

## Terminal actions

- **Sniper**: choose market scope (all, crypto, stocks, options), timeframe, minimum grade,
  optional symbols, risk %, and plan equity. Scans are stored in `terminal_scans` and
  `sniper_candidates`; rejected candidates show exact reasons.
- **Markets & Options search**: type a US ticker or company name in Markets to search any US
  stock or ETF (Yahoo Finance search with curated names and direct ticker fallback), then click
  a result to load its public quote and chart. Options accepts any US stock ticker or BTC-USD /
  ETH-USD in its input box (presets are datalist suggestions only), and accepts an OCC option
  symbol such as `AAPL270115C00200000` to open that underlying and expiry. The API accepts
  `expiration=YYYY-MM-DD`. Analytics are descriptive, not advice.
- **Automation**: seeded rules include two enabled rules: "Sniper scan - all markets" every 300
  seconds (alerts on grade A or higher; Telegram when configured, otherwise dry-run outbox) and
  "Sniper paper execution" every 900 seconds. The paper execution rule opens long simulated ticket
  buys for grade A or higher setups under explicit caps: max $250 all-in (notional plus fee) per
  order, 1 order per run, 2 orders per day per rule. A server ceiling also caps all automation
  orders at 20 orders and $5,000 all-in per UTC day across all rules. It buys spot crypto,
  stocks, and ETFs only (no option orders, no shorting). Fills need a valid public bid/ask and a
  fresh quote (crypto up to 120 seconds old, US stocks/ETFs up to 30 minutes), so stale or
  closed-market stock quotes are skipped. The options review, paper cycle, and report refresh
  rules are seeded disabled. Any Sniper rule can enable the "Place simulated ticket orders"
  option and set its own caps; option/report/paper rules cannot. The ticket still applies cash,
  minimum size, and 25% equity checks. On an existing database that has the original four
  default rules, startup adds the paper execution rule if it is missing. Create, edit, pause,
  run now, or delete rules; runs are append-only in `automation_runs`. Automation rules never
  send live orders.
- **Paper ticket**: buy or sell crypto spot, stocks, or ETFs using quantity or notional with
  market or limit orders. Market and marketable-limit orders fill against the public ask/bid plus
  fees and slippage. Buy fees are added to cost basis so realized PnL reconciles with cash.
  Resting limits are recorded open and do not auto-fill in this build; cancel them with the
  Cancel button in Ticket orders. Close any open ticket position with the Close button, which
  submits a simulated market sell for the full quantity. Ticket equity, cash, position value,
  exposure, and unrealized PnL mark against public quotes and feed the combined Portfolio
  topline after every fill, cancel, or close. No shorting; max order
  size is 25% of ticket equity. Automation can place market buys on this ticket when a Sniper
  rule enables `paper_ticket`; each order records its rule origin, and the rule's daily cap counts
  only that rule's automation-origin orders. Automation previews also require a valid spread and
  a fresh quote and reject orders whose all-in debit would pass the cap.
- **Live limit ticket** (Connections): enabled only when unlocked by env gates and armed with the
  checkbox. Real-money orders require a confirmation dialog. Server-side checks reject orders above
  the notional cap, daily notional/order limits, per-symbol cooldown, and defined-risk option
  caps (short single-leg opens blocked, whole contracts only, expired OCC rejected, long option
  max loss capped). Live account analysis shows single-leg option premium per share/contract,
  breakeven, max loss, expiry/DTE, contracts affordable, and a guarded-ticket prefill for OCC
  symbols. Every armed attempt is recorded in `execution_audit`; keys are never returned.

## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `DESK_DATA_DIR` | `data` | DuckDB directory (`desk.duckdb`). |
| `DESK_REPORT_DIR` | `reports` | Markdown report directory. |
| `DESK_EXCHANGE`, `DESK_SYMBOLS`, `DESK_TIMEFRAME`, `DESK_HISTORY_DAYS`, `DESK_FUNDING_DAYS` | see config | Original research desk settings. |
| `DESK_BIND_HOST`, `PORT` | `127.0.0.1`, `8000` | Bind address for `desk serve`. |
| `DESK_SCHEDULE_AT` | empty (off) | Optional UTC `HH:MM` daily research pipeline. |
| `DESK_ADMIN_TOKEN` | empty | Required for terminal writes behind a reverse proxy; browser sends `X-Desk-Token`. Without it, writes work only from direct loopback requests with no forwarding headers. |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | unset | Optional real Telegram alerts; otherwise dry-run outbox rows. |
| `PUBLIC_API_SECRET` (or `PUBLIC_COM_API_SECRET`) | unset | Public.com personal API secret, read from server env only. Leave unset to keep live routing locked. |
| `PUBLIC_ACCOUNT_ID` | unset | Optional Public.com account id; first brokerage account is used when unset. |
| `PUBLIC_API_BASE_URL` | `https://api.public.com` | Optional Public.com API base URL (HTTPS; HTTP only for local tests). |
| `DESK_LIVE_BROKER` | auto | `public` or `alpaca`. Auto prefers Public.com when its secret is set, then Alpaca keys, else Public.com (locked). |
| `ALPACA_API_KEY`, `ALPACA_API_SECRET` | unset | Optional Alpaca gateway credentials, read from server env only. |
| `ALPACA_ENV` | `paper` | `paper` (Alpaca paper endpoint) or `live` (real money). |
| `DESK_LIVE_TRADING` | unset | Must equal `I_UNDERSTAND_REAL_ORDERS` to unlock live order submission. |
| `DESK_LIVE_MAX_NOTIONAL` | `5000` | Server-side USD notional cap for one live order (options use a 100x multiplier; clamped to 10 through 10,000,000). |
| `DESK_LIVE_DAILY_MAX_NOTIONAL` | `5000` | Server-side USD notional cap across submitted live orders per UTC day (clamped to 10 through 10,000,000). |
| `DESK_LIVE_MAX_ORDERS_PER_DAY` | `10` | Maximum submitted/unknown live orders per UTC day in the same execution mode (1 through 1000). |
| `DESK_LIVE_SYMBOL_COOLDOWN_SECONDS` | `120` | Per-symbol cooldown after a submitted/unknown live order (0 through 86,400; 0 disables). |
| `DESK_LIVE_OPTIONS_MAX_LOSS` | `500` | Defined-risk max loss cap in USD for long single-leg option orders (clamped 1 through 1,000,000); also caps the option budget in live account analysis. |
| `DESK_LIVE_OPTIONS_MAX_CONTRACTS` | `10` | Maximum contracts per single-leg option order (1 through 1000). |
| `DESK_LIVE_SYNC_INTERVAL_SECONDS` | `60` | Read-only Public.com reconciliation sync interval in seconds (10 through 3600). |
| `DESK_LIVE_SYNC_STALE_SECONDS` | `180` | Age after which a live reconciliation snapshot is marked stale and warns in Live/Portfolio (30 through 14400). |
| `DESK_TICKET_PROTECTIONS` | `1` (on) | Set `0`, `off`, or `false` to disable all sim-ticket protections (cooldown, losing-close lock, daily loss lock). |
| `DESK_TICKET_COOLDOWN_MINUTES` | `60` | Per-symbol buy cooldown after a losing sell fill in the sim ticket; `0` disables it (0 to 1440). |
| `DESK_TICKET_MAX_LOSING_CLOSES_PER_DAY` | `3` | Losing-close lock on new sim-ticket buys until the next UTC day; `0` disables it (0 to 100). |
| `DESK_TICKET_DAILY_LOSS_PCT` | `2` | Daily realized-loss lock as a percent of starting ticket cash; `0` disables it (0 to 100). |

## Commands

| Command | What it does |
| --- | --- |
| `desk init` | Create schema, directories, and the paper account. |
| `desk status` | Show stored data counts, experiments, validations, paper state, latest report. |
| `desk data fetch` / `verify` / `quality` | Public OKX candles/funding/tickers, verification, quality checks. |
| `desk anomalies detect` / `list` | Causal volume/funding anomalies. |
| `desk news fetch` / `list` | Public RSS ingest and lexicon sentiment. |
| `desk strategies generate [--include-ml]` / `list` | Bounded candidate grid and registry. |
| `desk backtest run --strategy-id ID` | Exploratory in-sample backtest (recorded). |
| `desk research run [--include-ml]` | Train selection and holdout validation. |
| `desk validate run --strategy-id ID` | Holdout validation for one strategy. |
| `desk paper init` / `step` / `status` / `run` | Simulated strategy paper trading only. |
| `desk notify test` | Telegram check or dry-run record. |
| `desk report daily` | Write the Markdown report from DuckDB. |
| `desk daily [--include-ml]` | Full daily pipeline and report. |
| `desk schedule --at 06:00 [--include-ml]` | Daily pipeline scheduler. |
| `desk serve [--port 8000] [--paper-interval 300] [--schedule-at 06:00] [--include-ml] [--no-automation]` | TraderPro Terminal (`/`), classic desk (`/classic`), JSON API (`/api/terminal/*`, `/api/status`), continuous paper loop, automation loop (disable with `--no-automation`), and the read-only live reconciliation loop. |

## Optional machine-learning signals

The default candidate grid stays the 52 rule baseline candidates. Add `--include-ml` to
`strategies generate`, `research run`, `daily`, `schedule`, or `serve` to add the optional
cost-aware `ml_logistic` candidate (L2 logistic regression, causal features, forward 12-bar
label net of a 50 bps cost hurdle). It must pass the same holdout gates and paper eligibility
rules; rule templates remain the baseline. Holdout reuse caveat: changing the model after
seeing earlier holdout results reuses the same historical split, so treat those results as
research evidence.

## Feature map from named projects

The Connections view lists all 14 projects named in the request (OpenStock appears twice in the
request, so it has one entry): hummingbot, freqtrade, nautilus_trader, Lean, Open-Papertrade,
TradeMaster, OpenStock, QuantDinger, Stock-Prediction-Models, FinceptTerminal, OpenBB,
worldmonitor, yorkeccak/finance, and innotelinc/cashflow.

These are **feature-level adaptations, not copied or vendored code**. Examples: spread/liquidity
gates and cost-aware fills (hummingbot), dry-run automation and alerts (freqtrade), event-style
run and execution audit tables (nautilus_trader), multi-asset analytics, independent risk,
and the watchlist correlation monitor (Lean), simulated ticket ledger (Open-Papertrade), watchlist/chart/Sniper alerts (OpenStock),
rule-driven scan/paper/report automation (QuantDinger), optional holdout-gated ML
(Stock-Prediction-Models), dark terminal UI and option analytics (FinceptTerminal),
multi-provider public data, aligned correlation candles, and news pulse (OpenBB, worldmonitor), research workspace
(yorkeccak/finance), and for innotelinc/cashflow: Public.com live routing with secret-to-token
exchange, real-money confirmation on unlock and every order, quote-quality gates, a wheel
planner for US options, and the two-book paper cashflow ledger. All 14 entries have adapted
features and none claims full parity. `implemented` means the listed adapted scope is built;
`partial` marks the thin adaptations: **TradeMaster** (one tabular Q-learning agent), **QuantDinger**
(rule automation and a small local lab), **Stock-Prediction-Models** (four small CPU models), and
**worldmonitor** (one RSS pulse panel). Each partial row lists its limits in Connections. Not
included: market making, colocated low-latency execution, a deep RL library, multi-leg options
routing, and options chain history.

## Deployment

`Dockerfile` builds a Python 3.12 image that runs
`desk serve --include-ml --paper-interval 300 --paper-refresh-days 3` on port `8000` with
volumes `/app/data` and `/app/reports`. The terminal is at `/`; set `DESK_ADMIN_TOKEN` in
Coolify so writes work through NPM. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for Coolify,
NPM, and DNS steps and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for internals.

## Limitations

- Data defaults to public OKX spot/funding; other venues can be blocked or have gaps.
- Strategies are long-only spot and costs are simulated (15 bps fee, 5 bps slippage, capped
  square-root impact). The Research Lab defaults to 10 bps fee plus 5 bps slippage per position
  change and accepts explicit fee/slippage bps; results are research evidence, not a promise of
  future performance. The ticket uses stock costs (0 bps fee, 2 bps slippage, 5 bps impact
  coefficient, 30 bps cap) for stocks/ETFs.
- Sniper grades and options analytics are descriptive research output, not predictions or
  investment advice. No profitability is promised or implied.
- News sentiment is a transparent lexicon baseline; public RSS feeds only expose recent items.
- Paper fills use public top-of-book quotes plus costs and are simulations, not real fills.
- The Public.com adapter is verified against the live account with read-only snapshots and
  connection tests; live orders still carry risk. The Alpaca adapter is mock-tested only. Public.com
  live orders are real money; use small limits and check the brokerage account after every order.
- Resting limit orders in the sim ticket stay open until sync (manual, automation, or paper loop)
  sees a marketable quote; the sim ticket has no option order routing (crypto or stock). Live
  routing supports single-leg OCC option limit orders only;
  multi-leg spreads and the cashflow wheel planner are not automatic order routes.
- Automation ticket orders are simulated market buys only. They need an eligible LONG spot
  crypto, stock, or ETF setup that passes the rule grade and caps, plus a fresh quote with a
  valid bid/ask. Each rule's per-order cap is $10 to $10,000 all-in.
- MarketData.app's free tier rejected non-AAPL stock option chains during testing; those chains
  use Yahoo Finance fallback data, which has no greeks and may lack usable IVs when the US
  market is closed.
