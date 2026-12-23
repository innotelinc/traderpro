"""TraderPro Terminal: multi-asset public-data trading workstation.

This package adds a real-time GUI backend, a rule-based Sniper scanner, options analytics,
automation rules, a simulated order ticket, and an explicitly gated Alpaca order gateway.
Public market data only for analysis. Paper trading is the default. Live order routing is
locked unless the operator sets the documented environment gates and arms the session.
"""

from __future__ import annotations

__all__ = ["__version__"]
__version__ = "0.2.0"
