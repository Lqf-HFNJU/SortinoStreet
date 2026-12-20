"""Fee schedules and the configuration switch for simulated costs.

SimBroker deducts enabled fees from cash. Both modes use the configured
schedule for order previews and report equity directly from the broker.
In paper mode the broker already accounts for charges.

The cost models in markets/cost.py register as us_fixed, alpaca_fees and
flat_fee.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from sortinostreet.core.models import Order, OrderIntent


class CostModel(ABC):
    @abstractmethod
    def charge(self, intent: OrderIntent, fill: Order | None) -> float:
        """Virtual cost (>=0) for one order: commission + fees + slippage. `fill` is the
        broker's executed Order. By contract returns 0 when there is no real fill yet
        (filled_qty == 0) — SimBroker books cost only on actual fills, so unfilled /
        canceled orders incur nothing."""

    @abstractmethod
    def describe(self) -> str:
        """Human-readable model label for the run card (e.g. 'alpaca_fees')."""

    def estimate(self, intent: OrderIntent, fill: Order | None = None) -> float:
        """Preview cost for a hypothetical full fill (no ledger write). The default delegates to
        charge() with the fill as given, so a model whose charge() returns 0 without a real fill
        previews 0 — override it to price the intent."""
        return self.charge(intent, fill)

    def breakdown(self, intent: OrderIntent, fill: Order | None = None,
                  *, estimate: bool = True) -> dict:
        """Item-level cost breakdown. Default returns just the total; concrete models
        should override to expose commission/platform/regulatory/etc. line items."""
        total = self.estimate(intent, fill) if estimate else self.charge(intent, fill)
        return {"total": total}

    def settle_day(self) -> float:
        """Return the day's bill for a model that aggregates charges by day.

        Daily-billing models accumulate during charge() and round applicable fee totals
        up to whole cents once per fee type and day. Per-order models use the default
        0.0. The simulator calls this at session boundaries and terminal cutoffs;
        it must also be safe on days without fills."""
        return 0.0


@dataclass
class CostConfig:
    enabled: bool = True        # simulated cost switch; paper broker charges remain authoritative
    model: str = "us_fixed"     # COST_REGISTRY name; resolved per MarketProfile
