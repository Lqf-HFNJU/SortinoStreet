"""Market profiles bind trading rules, brokers, fees, calendars and data sources.

DataRouting lists the registered loaders for each data type. Configuration can
override the loader lists for bars, quotes, fundamentals and news.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from sortinostreet.core.rules import MarketRules


@dataclass(frozen=True)
class DataRouting:
    """Per-data-type loader-name chains (priority order; fallback on unavailable)."""
    bars: list[str]
    quote: list[str]
    fundamentals: list[str]
    news: list[str]
    macro_news: list[str] = field(default_factory=list)   # market-wide news chain (not symbol-tied)
    # fundamentals SECTION -> loader chain ("financials" uses the `fundamentals` chain above).
    fundamentals_sections: dict[str, list[str]] = field(default_factory=dict)

    def with_overrides(self, overrides: dict[str, list[str]]) -> "DataRouting":
        """Return a copy with any data-type chains replaced (from config)."""
        return replace(self, **{k: v for k, v in overrides.items()
                                if k in {"bars", "quote", "fundamentals", "news", "macro_news"}})


@dataclass(frozen=True)
class MarketProfile:
    name: str
    broker: str                     # BROKER_REGISTRY name
    data_routing: DataRouting
    cost_model: str                 # COST_REGISTRY name
    rules: MarketRules
    currency: str
    calendar: str = "nyse"          # MarketCalendar name; tz + sessions
    timezone: str = "UTC"           # IANA tz for PRESENTING time to the agent (America/New_York):
                                    # the agent must reason in the market's clock, not the server's.
                                    # Display-only — PIT/as_of stays a real instant regardless.
    default_universe: list[str] = field(default_factory=list)
    option_data: str | None = None  # OPTION_REGISTRY name if market supports options (else None)


# Registry of market profiles, wired in by markets/registry.py. A plain dict, not a Registry,
# to avoid a circular import.
MARKET_PROFILES: dict[str, MarketProfile] = {}


# A normalized name still needs a registered profile before it can be used.
MARKET_ALIASES = {
    "us": "us_equity", "nasdaq": "us_equity", "nyse": "us_equity",
    "hk": "hk_equity", "hkex": "hk_equity",
    "a": "a_share", "cn": "a_share", "ashare": "a_share",
}


def normalize_market(market: str) -> str:
    m = (market or "").strip().lower()
    return MARKET_ALIASES.get(m, m)
