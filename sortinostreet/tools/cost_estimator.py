"""Preview trading fees for a hypothetical trade using the configured cost model.

This benchmark-supplied tool is optional for harnesses. DayWeaveHarness contributes
it without a trading-phase gate; BaselineHarness contributes no tools or skills.
Where enabled, the trading-costs skill introduces it. A contract with or without
the O: prefix requires a position intent and a per-share premium."""
from __future__ import annotations

import math

from sortinostreet.core.models import OrderIntent, OrderType, PositionIntent, Side, TimeInForce
from sortinostreet.core.symbols import OCC_SYMBOL, normalize_symbol
from sortinostreet.tools.context import BenchContext


_VALID_INTENT = {p.value for p in PositionIntent}


def estimate_trade_cost(ctx: BenchContext, *, symbol: str, side: str,
                        qty: float | None = None, notional: float | None = None,
                        position_intent: str | None = None,
                        premium: float | None = None,
                        limit_price: float | None = None) -> dict:
    if ctx.cost_model is None:
        return {"error": "cost model is disabled for this run", "reason": "cost_disabled"}
    side_l = (side or "").strip().lower()
    if side_l not in ("buy", "sell"):
        return {"error": f"`side` must be 'buy' or 'sell'; got {side!r}", "reason": "invalid_side"}
    symbol = normalize_symbol(symbol)
    if position_intent is not None and position_intent not in _VALID_INTENT:
        return {"error": f"unknown position_intent {position_intent!r}",
                "reason": "invalid_position_intent", "valid": sorted(_VALID_INTENT)}
    if symbol.startswith("O:") and position_intent is None:
        return {"error": f"{symbol} is an option contract. Provide `position_intent` for this leg.",
                "reason": "missing_position_intent", "valid": sorted(_VALID_INTENT)}
    if position_intent is not None:
        if not OCC_SYMBOL.fullmatch(symbol):
            return {"error": "option estimate needs an OCC contract symbol from query_options",
                    "reason": "invalid_option_symbol"}
        if not position_intent.startswith(side_l + "_"):
            return {"error": f"{position_intent} is inconsistent with side={side_l}",
                    "reason": "invalid_position_intent"}
        if not qty:
            return {"error": "option estimate needs `qty` (number of contracts)",
                    "reason": "missing_qty"}
        if qty < 0 or not float(qty).is_integer() or notional is not None:
            return {"error": "pass a positive whole number of contracts in `qty` and omit `notional`",
                    "reason": "invalid_option_size"}
        if premium is None:
            return {"error": "option estimate needs `premium` (per-share, USD); fees depend on it",
                    "reason": "missing_premium",
                    "fix": "pass the contract price you would pay — query_options reports `last` "
                           "(bid/ask/mid are null in a replay, so there is no mid to read)"}
        price = float(premium)
        if not math.isfinite(price) or price < 0:
            return {"error": "option premium must be finite and nonnegative",
                    "reason": "invalid_premium"}
    else:
        # equity: need a price for value-based fees. Try limit_price → fresh quote → fail.
        price = limit_price
        if price is None:
            try:
                q = ctx.market_data.get_quote(symbol, as_of=ctx.clock.now())
                price = getattr(q, "last", None) or getattr(q, "ask", None) or getattr(q, "bid", None)
            except Exception:
                price = None
        if not price:
            return {"error": "no price available; pass `limit_price` or check the symbol",
                    "reason": "no_price"}
        if not (qty or notional):
            return {"error": "pass `qty` (shares) or `notional` (USD)",
                    "reason": "missing_size"}
    intent = OrderIntent(
        symbol=symbol, side=Side(side_l), qty=qty, notional=notional,
        order_type=OrderType.LIMIT, limit_price=price,
        time_in_force=TimeInForce.DAY,
        position_intent=PositionIntent(position_intent) if position_intent is not None else None,
    )
    bd = ctx.cost_model.breakdown(intent, fill=None, estimate=True)
    return {**bd, "note": "preview only — actual cost is charged on real fills; "
                          "unfilled or canceled orders cost nothing"}
