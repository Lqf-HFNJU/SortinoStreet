"""Register market components and resolve a market profile with routing overrides.

The registry currently provides a US equity profile.
"""
from __future__ import annotations

from dataclasses import replace

# import for side-effect: registers loaders / brokers / cost models / option data by name
from sortinostreet import brokers  # noqa: F401
import sortinostreet.data.loaders  # noqa: F401
import sortinostreet.data.providers.live  # noqa: F401  (registers LiveOptionData into OPTION_REGISTRY)
from sortinostreet.markets import cost  # noqa: F401
from sortinostreet.markets.profile import (
    MARKET_PROFILES, DataRouting, MarketProfile, normalize_market,
)
from sortinostreet.markets.us_equity import USEquityRules

# The market profile supplies the default loader order for each data type.
DEFAULT_ROUTING = {
    "us_equity": DataRouting(
        bars=["alpaca", "twelvedata", "yfinance"],
        quote=["alpaca", "twelvedata", "yfinance"],
        # Both financial statement sources provide filing dates.
        fundamentals=["polygon", "finnhub"],
        # Live news merges and deduplicates items across available sources.
        news=["polygon", "finnhub", "alpaca"],
        # The configured macro filter runs after merging market-wide news.
        macro_news=["polygon", "finnhub", "alpaca"],
        # section -> chain; first available source wins. "financials" uses `fundamentals` above.
        fundamentals_sections={
            "profile":   ["finnhub", "yfinance"],
            "valuation": ["finnhub", "yfinance"],
            "analyst":   ["yfinance", "finnhub"],
            "analyst_changes": ["yfinance"],
            "research":  ["yfinance"],
            "ownership": ["yfinance"],
            "institutional_holders": ["yfinance"],
            "insider":   ["finnhub", "yfinance"],
            "earnings":  ["finnhub", "yfinance"],
            "estimates": ["yfinance", "alpha_vantage"],
            "calendar":  ["yfinance", "finnhub", "polygon"],
            "alt_data":  ["finnhub"],
        },
    ),
}

from sortinostreet.markets.universe import all_symbols

# Last-resort universe, reached only when a config blanks BOTH `universe` and `universe_file`
# (precedence ladder: evaluation/runtime.py build_environment). all_symbols() parses the same yaml
# universe_file defaults to, so pointing universe_file elsewhere bypasses this entirely.
DEFAULT_UNIVERSE = {
    "us_equity": all_symbols(),
}

MARKET_PROFILES["us_equity"] = MarketProfile(
    name="us_equity",
    broker="alpaca",
    data_routing=DEFAULT_ROUTING["us_equity"],
    cost_model="us_fixed",
    rules=USEquityRules(),
    currency="USD",
    calendar="nyse",
    timezone="America/New_York",     # present time to the agent in ET, not server localtime
    default_universe=DEFAULT_UNIVERSE["us_equity"],
    option_data="alpaca",            # options supported on US equities (Alpaca us_option)
)


def resolve_profile(market: str, data_overrides: dict[str, list[str]] | None = None) -> MarketProfile:
    """Normalise the market name, fetch its profile, and apply config routing
    overrides. Raises KeyError with the known set if the market is unwired."""
    name = normalize_market(market)
    if name not in MARKET_PROFILES:
        raise KeyError(f"unknown market {market!r} (normalised {name!r}); "
                       f"wired: {sorted(MARKET_PROFILES)}")
    profile = MARKET_PROFILES[name]
    if data_overrides:
        profile = replace(profile, data_routing=profile.data_routing.with_overrides(data_overrides))
    return profile
