"""Optional interface for option discovery and per-contract quotes.

MarketProfile selects an OptionData implementation when options are supported;
otherwise option tools are unavailable. The interface backs get_derivatives
for strike/expiry discovery and query_options for quotes and Greeks. Every
lookup is gated by as_of."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from sortinostreet.core.models import OptionContract


class OptionData(ABC):
    @abstractmethod
    def get_option_chain(
        self,
        underlying: str,
        *,
        as_of: datetime,
        expiration: str | None = None,      # "YYYY-MM-DD" exact expiry
        expiration_gte: str | None = None,  # "YYYY-MM-DD" earliest expiry (e.g. skip 0-DTE)
        expiration_lte: str | None = None,  # "YYYY-MM-DD" latest expiry (e.g. bound to near-term)
        option_type: str | None = None,     # "call" | "put"
        strike_gte: float | None = None,
        strike_lte: float | None = None,
        limit: int | None = 50,
        with_greeks: bool = True,           # False → skip greeks (a summary that only needs
                                            # the strike/expiry grid; big speedup on wide chains)
    ) -> list[OptionContract]:
        """Tradable contracts for an underlying at/before as_of, with quotes/greeks.

        limit counts eligible results; None returns all matching contracts.
        Discovery uses the full chain to summarize expiry and strike availability."""

    @abstractmethod
    def get_option_quote(self, symbol: str, *, as_of: datetime) -> OptionContract:
        """Latest quote for one OCC contract symbol."""

    def get_option_quotes(self, symbols, *, as_of: datetime) -> dict:
        """Latest quotes for one or more OCC symbols, keyed by symbol. Default loops
        get_option_quote; impls SHOULD override with a single batched snapshot call."""
        out = {}
        for s in symbols:
            try:
                out[s] = self.get_option_quote(s, as_of=as_of)
            except Exception:
                continue
        return out

    def contract_exists(self, occ: str, *, as_of: datetime) -> bool:
        """True if the OCC contract is a real, listed, unexpired contract at as_of. Used to
        reject orders for fabricated/expired/not-yet-listed OCC symbols before they reach the
        broker (a real broker rejects these synchronously). Default: parse the OCC and query
        the chain for that exact strike/expiry/type; impls SHOULD override with a cheaper check."""
        try:
            body = occ[2:] if occ.startswith("O:") else occ
            strike = int(body[-8:]) / 1000.0
            otype = "call" if body[-9] == "C" else "put"
            ymd = body[-15:-9]
            expiry = f"20{ymd[0:2]}-{ymd[2:4]}-{ymd[4:6]}"
            underlying = body[:-15]
        except (ValueError, IndexError):
            return False
        chain = self.get_option_chain(underlying, as_of=as_of, expiration=expiry,
                                      option_type=otype, strike_gte=strike, strike_lte=strike,
                                      limit=1, with_greeks=False)
        return bool(chain)
