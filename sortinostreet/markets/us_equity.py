"""US equity market specifics: USEquityRules + the us_equity MarketProfile pieces.

USEquityRules implements the core.rules ABC; the profile itself is assembled in
markets/registry.py. T+1 settlement, no daily price limit, shorting allowed, and FRACTIONAL
shares both ways. The rules must match the broker's real capability: declaring equities
non-fractional while Alpaca paper fills fractionals leaves "buy with notional → leftover 0.6
shares → round-to-0 on sell" unclosable.
"""
from __future__ import annotations

from sortinostreet.core.clock import Clock
from sortinostreet.core.models import OrderIntent, Position
from sortinostreet.core.rules import MarketRules


class USEquityRules(MarketRules):
    def can_execute(
        self, intent: OrderIntent, positions: list[Position], clock: Clock
    ) -> tuple[bool, str]:
        # No T+N sell-lock for settled longs, no price-limit halts. Shorting and PDT/locate are
        # enforced by Alpaca server-side — live truth lives at the broker, not here.
        return True, ""

    def round_size(self, symbol: str, qty: float) -> float:
        # Fractional shares allowed for equities. Options are NOT rounded here: a non-whole option
        # qty must be REJECTED at submit, never silently rounded.
        return float(qty)

    @staticmethod
    def is_whole_contracts(qty: float) -> bool:
        # Alpaca validates "qty is a whole number" for options.
        return abs(qty - round(qty)) < 1e-9

    @staticmethod
    def option_price_tick(price: float) -> float:
        # US listed-option minimum increments: $0.01 below $3.00, $0.05 at/above.
        return 0.01 if price < 3.00 else 0.05

    @classmethod
    def is_valid_option_price(cls, price: float) -> bool:
        # Alpaca rejects sub-penny / off-increment option prices rather than rounding them.
        if price is None:
            return True
        tick = cls.option_price_tick(price)
        return abs(price / tick - round(price / tick)) < 1e-6

    def settlement_days(self) -> int:
        return 1

    def has_price_limit(self) -> bool:
        return False

    def price_limit_pct(self) -> float | None:
        return None
