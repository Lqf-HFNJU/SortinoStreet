"""Trading rules supplied by a market profile.

The rules describe order eligibility, tradable quantities, settlement and
price limits. The broker determines whether a submitted order fills.
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from sortinostreet.core.clock import Clock
from sortinostreet.core.models import OrderIntent, Position


class MarketRules(ABC):
    @abstractmethod
    def can_execute(
        self, intent: OrderIntent, positions: list[Position], clock: Clock
    ) -> tuple[bool, str]:
        """Return whether the order is allowed and a reason for any rejection."""

    @abstractmethod
    def round_size(self, symbol: str, qty: float) -> float:
        """Round a quantity to the symbol's tradable lot size."""

    @abstractmethod
    def settlement_days(self) -> int:
        """Return the number of trading days from trade to settlement."""

    @abstractmethod
    def has_price_limit(self) -> bool:
        """Whether the market imposes daily price limits."""

    @abstractmethod
    def price_limit_pct(self) -> float | None:
        """Return the daily price limit as a fraction, or None when unrestricted."""
