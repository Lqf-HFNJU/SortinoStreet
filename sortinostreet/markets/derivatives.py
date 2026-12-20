"""Look up single-stock leveraged, inverse and income ETFs in the configured universe.

Coverage follows the run's universe file.
The lookup excludes sector funds and leaves pricing to get_quote or get_bars.
"""
from __future__ import annotations

from sortinostreet.markets.universe import DEFAULT_CATALOG, InstrumentCatalog, single_stock_etfs


def related_etfs(symbol: str, catalog: InstrumentCatalog = DEFAULT_CATALOG) -> list[dict]:
    """Related ETFs for `symbol`, each with leverage/direction/name plus a `use` hint so the agent
    knows what the instrument does."""
    out: list[dict] = []
    for tic, lev, direction, name in single_stock_etfs(symbol, catalog):
        use = {"long": f"{lev} leveraged LONG {symbol} (amplified upside)",
               "short": (f"{lev} inverse {symbol} (profit if {symbol} falls)" if lev == "1x"
                         else f"{lev} leveraged inverse {symbol} (amplified profit if {symbol} falls)"),
               "income": f"{symbol} option-income overlay (covered-call yield, capped upside)"}[direction]
        out.append({"symbol": tic, "name": name, "relation": f"single_stock_{direction}_{lev}",
                    "leverage": lev, "direction": direction, "use": use})
    return out
