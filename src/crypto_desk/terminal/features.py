"""Feature map for the open-source projects named in the terminal request.

This is a feature-level adaptation map, not a vendor dump. No third-party repository code
is copied into TraderPro. Each entry says what idea was adapted and how far it is built.
"""

from __future__ import annotations

FEATURE_MIGRATIONS: tuple[dict[str, str], ...] = (
    {
        "repo": "hummingbot/hummingbot",
        "url": "https://github.com/hummingbot/hummingbot",
        "source_focus": "Multi-venue crypto market data, spread/liquidity checks, execution cost awareness.",
        "migrated": "Public OKX (USDT) and Coinbase (USD) crypto quotes with a Markets cross-venue check for spread and cross-gap; spread and dollar-volume gates in the Sniper; fills at bid/ask with fee, slippage, and square-root impact.",
        "status": "implemented",
    },
    {
        "repo": "freqtrade/freqtrade",
        "url": "https://github.com/freqtrade/freqtrade",
        "source_focus": "Strategy automation, dry-run/paper mode, protections, Telegram.",
        "migrated": "Interval automation rules, dry-run paper cycles, ATR stop/target plans, risk kill switch, Telegram dry-run or real alerts, and ticket protections (60-minute per-symbol cooldown after a losing close; daily loss-limit and losing-close lock on new buys).",
        "status": "implemented",
    },
    {
        "repo": "nautechsystems/nautilus_trader",
        "url": "https://github.com/nautechsystems/nautilus_trader",
        "source_focus": "Event-driven trading engine with explicit order and risk events.",
        "migrated": "Background automation loop, append-only automation runs, ticket order event journal (submitted, filled, cancelled), resting-limit auto-fill through sync or the paper loop, risk decisions and execution audit tables, explicit paper and live gates.",
        "status": "implemented",
    },
    {
        "repo": "QuantConnect/Lean",
        "url": "https://github.com/QuantConnect/Lean",
        "source_focus": "Multi-asset algorithmic engine, portfolio construction, risk management.",
        "migrated": "Crypto, stock, ETF, and option analytics in one terminal; independent risk manager; order ticket with position and exposure limits; watchlist correlation and overlap monitor; inverse-volatility allocation planner capped at 25% per symbol in Risk.",
        "status": "implemented",
    },
    {
        "repo": "Open-Papertrade/Open-Papertrade",
        "url": "https://github.com/Open-Papertrade/Open-Papertrade",
        "source_focus": "Paper trading simulator before risking capital.",
        "migrated": "Sim order ticket with live public quotes, market and marketable-limit fills, resting-limit fills on sync, cash and position ledger, realized PnL and fee tracking, protections, and CSV export.",
        "status": "implemented",
    },
    {
        "repo": "TradeMaster-NTU/TradeMaster",
        "url": "https://github.com/TradeMaster-NTU/TradeMaster",
        "source_focus": "Reinforcement-learning trading research and portfolio evaluation.",
        "migrated": "Walk-forward training screen, holdout gates, optional causal ML baseline, and a Research lab with a tabular Q-learning long/flat agent trained on causal features and evaluated on a 70/30 holdout split with costs.",
        "status": "partial",
        "status_label": "adapted scope only",
        "limitations": "Thin adaptation, not full parity: one tabular Q-learning agent. No deep RL library, multi-agent portfolio allocation, or the full TradeMaster model set.",
    },
    {
        "repo": "Open-Dev-Society/OpenStock",
        "url": "https://github.com/Open-Dev-Society/OpenStock",
        "source_focus": "Market tracking, watchlists, alerts, and company insight.",
        "migrated": "Persistent multi-asset watchlist, live quote table, candlestick chart, Sniper alerts through automation rules, and SEC EDGAR company insight on Markets.",
        "status": "implemented",
    },
    {
        "repo": "OpenByteInc/QuantDinger",
        "url": "https://github.com/OpenByteInc/QuantDinger",
        "source_focus": "Self-hosted agentic research, strategy runs, backtesting.",
        "migrated": "Automation rules that run scans, options reviews, paper cycles (including ticket order sync), and report refreshes with an audit trail; Research lab for RL and prediction model comparisons; existing research/backtest desk.",
        "status": "partial",
        "status_label": "adapted scope only",
        "limitations": "Thin adaptation, not full parity: rule-based automation and a small local research lab. No agentic AI workflow, hosted strategy marketplace, or live execution engine.",
    },
    {
        "repo": "huseinzol05/Stock-Prediction-Models",
        "url": "https://github.com/huseinzol05/Stock-Prediction-Models",
        "source_focus": "Collection of ML and deep-learning market prediction models.",
        "migrated": "Optional cost-aware logistic ML signal under the same holdout gates plus a Research lab model zoo (constant baseline, logistic regression, one-hidden-layer MLP, gradient-boosted decision stumps) evaluated on a causal holdout split.",
        "status": "partial",
        "status_label": "adapted scope only",
        "limitations": "Thin adaptation, not full parity: four small CPU models on public candles. No LSTM, GRU, transformer, or the full Stock-Prediction-Models collection.",
    },
    {
        "repo": "Fincept-Corporation/FinceptTerminal",
        "url": "https://github.com/Fincept-Corporation/FinceptTerminal",
        "source_focus": "Financial terminal UI, analytics, research, and data dashboards.",
        "migrated": "Dark trading workstation UI, candlestick charts, cross-venue quote table, Sniper scanner, option-chain analytics with greeks and IV, risk calculator, watchlist correlation heat table, allocation planner, CSV ticket export, company insight, research view.",
        "status": "implemented",
    },
    {
        "repo": "openbq-org/OpenBB",
        "url": "https://github.com/openbq-org/OpenBB",
        "source_focus": "Open investment research platform and multi-asset public data.",
        "migrated": "Multi-provider public data (OKX, Coinbase, Yahoo Finance, MarketData.app, SEC EDGAR filings and XBRL facts), aligned public daily candles for correlation and allocation, daily report, macro/news pulse from stored RSS.",
        "status": "implemented",
    },
    {
        "repo": "koala73/worldmonitor",
        "url": "https://github.com/koala73/worldmonitor",
        "source_focus": "Real-time global intelligence and news monitoring dashboard.",
        "migrated": "Global pulse panel driven by stored public RSS articles with lexicon sentiment, source links, and a summary strip (positive/neutral/negative counts, average score, top sources).",
        "status": "partial",
        "status_label": "adapted scope only",
        "limitations": "Thin adaptation, not full parity: one RSS pulse panel with a small lexicon. No live global event map, conflict tracking, geolocation, or real-time alerting.",
    },
    {
        "repo": "yorkeccak/finance",
        "url": "https://github.com/yorkeccak/finance",
        "source_focus": "Financial research assistant over public filings and market data.",
        "migrated": "Research workspace with holdout validations, experiment counts, ML artifacts, latest Markdown report, Research lab, and SEC EDGAR company insight (filings and fundamentals) on Markets.",
        "status": "implemented",
    },
    {
        "repo": "innotelinc/cashflow",
        "url": "https://github.com/innotelinc/cashflow",
        "source_focus": "Options-income paper workspace: Public.com live routing, quote-quality gates, real-money confirmation, wheel/income planner, and cashflow risk summaries.",
        "migrated": "Public.com live gateway (secret-to-token exchange, account lookup, limit stock/ETF/option/crypto orders, real-money confirmation on unlock and every order); cashflow-style option quote-quality flags and wheel planner for US options; two-book paper cashflow ledger (starting cash, buy/sell notional, fees, realized PnL, cash).",
        "status": "implemented",
    },
)

MIGRATION_NOTE = (
    "Feature-level adaptations only. No repository was vendored or copied wholesale. All 14 "
    "named projects have adapted features, and none of these rows claims full parity with the "
    "source project. 'implemented' means the adapted scope described in each row is built and "
    "tested. 'partial' marks thin adaptations (TradeMaster, QuantDinger, "
    "Stock-Prediction-Models, worldmonitor) where only the listed narrow scope is built. "
    "Not full parity: no market making, colocated low-latency execution, deep RL library, "
    "multi-leg options routing, or options chain history. Public data only; paper execution "
    "is the default. Live broker adapters are checked against the live Public.com account "
    "only when server credentials are set."
)


__all__ = ["FEATURE_MIGRATIONS", "MIGRATION_NOTE"]
