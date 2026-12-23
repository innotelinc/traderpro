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
        "migrated": "Public OKX quotes and candles; spread and dollar-volume gates in the Sniper; fills at bid/ask with fee, slippage, and square-root impact.",
        "status": "partial",
    },
    {
        "repo": "freqtrade/freqtrade",
        "url": "https://github.com/freqtrade/freqtrade",
        "source_focus": "Strategy automation, dry-run/paper mode, protections, Telegram.",
        "migrated": "Interval automation rules, dry-run paper cycles, ATR stop/target plans, risk kill switch, Telegram dry-run or real alerts.",
        "status": "partial",
    },
    {
        "repo": "nautechsystems/nautilus_trader",
        "url": "https://github.com/nautechsystems/nautilus_trader",
        "source_focus": "Event-driven trading engine with explicit order and risk events.",
        "migrated": "Background automation loop, append-only automation runs, risk decisions and execution audit tables, explicit paper and live gates.",
        "status": "partial",
    },
    {
        "repo": "QuantConnect/Lean",
        "url": "https://github.com/QuantConnect/Lean",
        "source_focus": "Multi-asset algorithmic engine, portfolio construction, risk management.",
        "migrated": "Crypto, stock, ETF, and option analytics in one terminal; independent risk manager; order ticket with position and exposure limits; watchlist correlation and overlap monitor in Risk.",
        "status": "partial",
    },
    {
        "repo": "Open-Papertrade/Open-Papertrade",
        "url": "https://github.com/Open-Papertrade/Open-Papertrade",
        "source_focus": "Paper trading simulator before risking capital.",
        "migrated": "Sim order ticket with live public quotes, market and marketable-limit fills, cash and position ledger, realized PnL and fee tracking.",
        "status": "implemented",
    },
    {
        "repo": "TradeMaster-NTU/TradeMaster",
        "url": "https://github.com/TradeMaster-NTU/TradeMaster",
        "source_focus": "Reinforcement-learning trading research and portfolio evaluation.",
        "migrated": "Existing walk-forward training screen, holdout gates, and optional causal ML baseline; RL agents are not included.",
        "status": "partial",
    },
    {
        "repo": "Open-Dev-Society/OpenStock",
        "url": "https://github.com/Open-Dev-Society/OpenStock",
        "source_focus": "Market tracking, watchlists, alerts, and company insight.",
        "migrated": "Persistent multi-asset watchlist, live quote table, candlestick chart, Sniper alerts through automation rules.",
        "status": "implemented",
    },
    {
        "repo": "OpenByteInc/QuantDinger",
        "url": "https://github.com/OpenByteInc/QuantDinger",
        "source_focus": "Self-hosted agentic research, strategy runs, backtesting.",
        "migrated": "Automation rules that run scans, options reviews, paper cycles, and report refreshes with an audit trail; existing research/backtest desk.",
        "status": "partial",
    },
    {
        "repo": "huseinzol05/Stock-Prediction-Models",
        "url": "https://github.com/huseinzol05/Stock-Prediction-Models",
        "source_focus": "Collection of ML and deep-learning market prediction models.",
        "migrated": "Optional cost-aware logistic ML signal that must pass the same holdout gates; no deep model zoo.",
        "status": "partial",
    },
    {
        "repo": "Fincept-Corporation/FinceptTerminal",
        "url": "https://github.com/Fincept-Corporation/FinceptTerminal",
        "source_focus": "Financial terminal UI, analytics, research, and data dashboards.",
        "migrated": "Dark trading workstation UI, candlestick charts, Sniper scanner, option-chain analytics with greeks and IV, risk calculator, watchlist correlation heat table, research view.",
        "status": "partial",
    },
    {
        "repo": "openbq-org/OpenBB",
        "url": "https://github.com/openbq-org/OpenBB",
        "source_focus": "Open investment research platform and multi-asset public data.",
        "migrated": "Multi-provider public data (OKX, Yahoo Finance chart, MarketData.app), aligned public daily candles for the Risk correlation monitor, daily report, macro/news pulse from stored RSS.",
        "status": "partial",
    },
    {
        "repo": "koala73/worldmonitor",
        "url": "https://github.com/koala73/worldmonitor",
        "source_focus": "Real-time global intelligence and news monitoring dashboard.",
        "migrated": "Global pulse panel driven by stored public RSS articles with lexicon sentiment and source links.",
        "status": "partial",
    },
    {
        "repo": "yorkeccak/finance",
        "url": "https://github.com/yorkeccak/finance",
        "source_focus": "Financial research assistant over public filings and market data.",
        "migrated": "Research workspace with holdout validations, experiment counts, ML artifacts, and the latest Markdown report.",
        "status": "partial",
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
    "named projects have adapted features; status 'partial' means only part of the source scope "
    "is adapted. Not included: market making, colocated low-latency execution, RL model zoo, "
    "multi-leg options routing, and options chain history. Live broker adapters are mock-tested "
    "only and not verified against funded accounts."
)


__all__ = ["FEATURE_MIGRATIONS", "MIGRATION_NOTE"]
