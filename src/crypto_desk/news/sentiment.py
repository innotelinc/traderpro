"""Transparent finance/crypto lexicon sentiment scorer.

No external model or API is used. Every score can be traced to weighted terms in the
headline and summary, with simple negation handling. This is a baseline, not a claim of
state-of-the-art language understanding.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

_TOKEN_RE = re.compile(r"[a-z]+(?:'[a-z]+)?")
_SENTENCE_RE = re.compile(r"[.!?;:\n]+")

POSITIVE_TERMS: dict[str, float] = {
    "surge": 1.0, "surges": 1.0, "surged": 1.0,
    "soar": 1.0, "soars": 1.0, "soared": 1.0,
    "rally": 0.9, "rallies": 0.9, "rallied": 0.9,
    "gain": 0.6, "gains": 0.6, "gained": 0.6,
    "rise": 0.5, "rises": 0.5, "rose": 0.5,
    "climb": 0.6, "climbs": 0.6, "climbed": 0.6,
    "jump": 0.8, "jumps": 0.8, "jumped": 0.8,
    "bullish": 1.0, "bull": 0.5, "bulls": 0.5,
    "upgrade": 0.6, "upgrades": 0.6, "upgraded": 0.6,
    "approval": 0.8, "approves": 0.8, "approved": 0.8,
    "adoption": 0.7, "inflow": 0.7, "inflows": 0.7,
    "accumulation": 0.6, "breakout": 0.8,
    "recovery": 0.7, "recovers": 0.7, "rebound": 0.8, "rebounds": 0.8,
    "partnership": 0.5, "launch": 0.3, "launches": 0.3,
    "record": 0.4, "optimism": 0.7, "optimistic": 0.7,
    "confidence": 0.5, "growth": 0.5, "expands": 0.4,
    "profit": 0.5, "profits": 0.5, "profitable": 0.6,
    "win": 0.5, "wins": 0.5, "success": 0.6, "successful": 0.6,
    "clarity": 0.4, "milestone": 0.5, "demand": 0.4,
    "strong": 0.6, "strength": 0.6, "buyback": 0.6,
}

NEGATIVE_TERMS: dict[str, float] = {
    "crash": 1.0, "crashes": 1.0, "crashed": 1.0,
    "plunge": 1.0, "plunges": 1.0, "plunged": 1.0,
    "tumble": 0.9, "tumbles": 0.9, "tumbled": 0.9,
    "slide": 0.6, "slides": 0.6, "slid": 0.6,
    "drop": 0.7, "drops": 0.7, "dropped": 0.7,
    "fall": 0.6, "falls": 0.6, "fell": 0.6,
    "bearish": 1.0, "bear": 0.5, "bears": 0.5,
    "selloff": 1.0, "sell-off": 1.0, "selloffs": 1.0,
    "dump": 0.9, "dumps": 0.9, "dumped": 0.9,
    "correction": 0.5,
    "hack": 1.2, "hacked": 1.2, "hacker": 1.0, "hackers": 1.0,
    "exploit": 1.1, "exploited": 1.1, "breach": 1.0,
    "fraud": 1.1, "scam": 1.1, "stolen": 1.0, "theft": 1.0,
    "bankruptcy": 1.2, "bankrupt": 1.2, "insolvency": 1.1,
    "collapse": 1.0, "collapses": 1.0, "collapsed": 1.0,
    "lawsuit": 0.7, "sued": 0.7, "penalty": 0.6,
    "sanction": 0.7, "sanctions": 0.7, "ban": 0.9, "bans": 0.9, "banned": 0.9,
    "crackdown": 0.8, "outflow": 0.7, "outflows": 0.7,
    "liquidation": 0.8, "liquidations": 0.8, "liquidated": 0.8,
    "loss": 0.7, "losses": 0.7, "warning": 0.7, "warns": 0.6,
    "risk": 0.3, "risks": 0.3, "fear": 0.7, "fears": 0.7, "panic": 0.9,
    "weak": 0.6, "weakness": 0.6, "recession": 0.8,
    "delay": 0.5, "delays": 0.5, "delayed": 0.5,
    "reject": 0.7, "rejects": 0.7, "rejected": 0.7, "rejection": 0.8,
    "downgrade": 0.7, "downgrades": 0.7, "vulnerability": 0.7,
    "outage": 0.7, "halt": 0.5, "halts": 0.5, "halted": 0.5, "suspended": 0.6,
    "fail": 0.4, "fails": 0.4, "failed": 0.4, "failure": 0.5,
}

NEGATORS: frozenset[str] = frozenset(
    {
        "not", "no", "never", "without", "cannot", "cant", "can't",
        "dont", "don't", "doesnt", "doesn't", "didnt", "didn't",
        "wont", "won't", "isnt", "isn't", "arent", "aren't",
        "wasnt", "wasn't", "werent", "weren't", "hardly", "barely",
    }
)

TITLE_WEIGHT = 2.0
SUMMARY_WEIGHT = 1.0
NEGATION_WINDOW = 2  # look back at most two tokens in the same sentence
LABEL_THRESHOLD = 0.15


@dataclass(frozen=True)
class SentimentResult:
    score: float
    label: str
    pos_terms: int
    neg_terms: int
    matched_terms: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "score": self.score,
            "label": self.label,
            "pos_terms": self.pos_terms,
            "neg_terms": self.neg_terms,
            "matched_terms": list(self.matched_terms),
        }


def _score_text(text: str) -> tuple[float, int, int, list[str]]:
    total = 0.0
    pos = 0
    neg = 0
    matched: list[str] = []
    for sentence in _SENTENCE_RE.split(text.lower()):
        tokens = _TOKEN_RE.findall(sentence)
        for i, token in enumerate(tokens):
            weight = 0.0
            if token in POSITIVE_TERMS:
                weight = POSITIVE_TERMS[token]
            elif token in NEGATIVE_TERMS:
                weight = -NEGATIVE_TERMS[token]
            if weight == 0.0:
                continue
            negated = any(tok in NEGATORS for tok in tokens[max(0, i - NEGATION_WINDOW):i])
            if negated:
                weight = -weight
            total += weight
            if weight > 0:
                pos += 1
            else:
                neg += 1
            sign = "+" if weight > 0 else "-"
            matched.append(f"{token}:{sign}{abs(weight):.1f}")
    return total, pos, neg, matched


def analyze_sentiment(title: str, summary: str = "") -> SentimentResult:
    """Score a headline and optional summary in [-1, 1] with a transparent lexicon."""
    title_total, pos_t, neg_t, matched_t = _score_text(title or "")
    summary_total, pos_s, neg_s, matched_s = _score_text(summary or "")
    # Keep the raw weighted sum so the score can be re-derived by hand from matched terms.
    net = TITLE_WEIGHT * title_total + SUMMARY_WEIGHT * summary_total
    score = round(math.tanh(net / 2.0), 6)
    if score >= LABEL_THRESHOLD:
        label = "positive"
    elif score <= -LABEL_THRESHOLD:
        label = "negative"
    else:
        label = "neutral"
    return SentimentResult(
        score=score,
        label=label,
        pos_terms=pos_t + pos_s,
        neg_terms=neg_t + neg_s,
        matched_terms=tuple(matched_t + matched_s),
    )
