"""Identify macroeconomic news by source and keywords in the headline and summary."""
from __future__ import annotations

import re

# Exclude press release distributors by case-insensitive substring in the source name.
_SOURCE_BLACKLIST = (
    "globenewswire", "globe newswire", "pr newswire", "prnewswire",
    "business wire", "businesswire", "accesswire", "newsfile",
)

# Word boundaries keep abbreviations such as PPI from matching inside longer words.
_STRONG = (
    # monetary policy / rates
    "federal reserve", "the fed", "fomc", "powell", "rate cut", "rate hike",
    "monetary policy", "treasury yield", "treasury yields", "yield curve", "central bank",
    # inflation / prices
    "inflation", "cpi", "ppi", "pce", "consumer price", "producer price", "deflation",
    # growth / labor
    "gdp", "jobs report", "nonfarm", "payroll", "payrolls", "unemployment",
    "jobless claims", "labor market",
    # commodities as macro
    "opec", "brent", "wti", "crude",
    # geopolitics / policy
    "strait of hormuz", "ceasefire", "government shutdown", "stimulus", "trade war",
    "sanction", "sanctions", "geopolit",
    # broad market (specific indices/instruments)
    "vix", "volatility index", "dow jones", "nasdaq 100", "nasdaq composite",
)

# These terms also occur in company news, so weak matches must be distinct.
_WEAK = (
    "s&p 500", "stock market", "wall street", "oil price", "oil prices", "energy prices",
    "gold price", "interest rate", "interest rates", "bond market", "basis points",
    "10-year", "iran", "israel", "ukraine", "russia", "china", "trump", "military",
    "pentagon", "white house", "defense", "market selloff", "market sell-off",
    "market crash", "market rally", "economic growth", "trade deal", "trade talks",
    "commodity", "recession", "tariff", "tariffs",
)

_STRONG_RE = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in _STRONG) + r")\b", re.IGNORECASE)
_WEAK_RE = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in _WEAK) + r")\b", re.IGNORECASE)


def is_macro_news(headline: str, summary: str, source: str) -> bool:
    """Exclude listed sources, then require one strong term or two distinct weak terms."""
    src = (source or "").lower()
    if any(b in src for b in _SOURCE_BLACKLIST):
        return False
    text = f"{headline or ''} {summary or ''}"
    if _STRONG_RE.search(text):
        return True
    distinct_weak = {m.group(0).lower() for m in _WEAK_RE.finditer(text)}
    return len(distinct_weak) >= 2


class RuleMacroFilter:
    """The default MacroNewsFilter — applies the two-tier keyword+source heuristic
    (`is_macro_news`) to each item. Stateless; no network, no config."""

    def keep(self, items):
        return [n for n in items if is_macro_news(n.headline, n.summary, n.source)]
