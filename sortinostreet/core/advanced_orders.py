"""Shared price rules for linked equity orders at submission."""
from __future__ import annotations

import math
from decimal import Decimal

from sortinostreet.core.models import OrderClass, OrderIntent, OrderType, Side, TimeInForce


def needs_advanced_market_price(intent: OrderIntent) -> bool:
    """A stop-loss also has a market reference when the entry has a fixed price."""
    return intent.order_class is not OrderClass.SIMPLE and (
        intent.stop_loss_stop is not None or intent.order_type is OrderType.MARKET)


def _positive(value) -> bool:
    try:
        return not isinstance(value, bool) and math.isfinite(value) and value > 0
    except (TypeError, ValueError, OverflowError):
        return False


def advanced_order_rejection(intent: OrderIntent, market_price: float | None = None) -> str | None:
    """Validate the entry and linked exits against known submission-time prices.

    A resting entry can use its explicit price when a current mark is unavailable.
    Market entries and OCO exits require a current mark. The stop-loss direction
    follows the exit side, which is already the supplied side on an OCO.
    """
    if intent.order_class is OrderClass.SIMPLE:
        return None
    if intent.time_in_force not in (TimeInForce.DAY, TimeInForce.GTC):
        return "bracket, oto and oco require time_in_force='day' or 'gtc'"
    if intent.extended_hours:
        return "bracket, oto and oco do not support extended_hours"

    tp, stop, stop_limit = intent.take_profit_limit, intent.stop_loss_stop, intent.stop_loss_limit
    for name, value in (("qty", intent.qty), ("notional", intent.notional),
                        ("limit_price", intent.limit_price), ("stop_price", intent.stop_price),
                        ("take_profit", tp), ("stop_loss", stop), ("stop_loss_limit", stop_limit)):
        if value is not None and not _positive(value):
            return f"{name} must be a finite positive number"

    oco = intent.order_class is OrderClass.OCO
    kind = intent.order_type
    if oco:
        if intent.limit_price is not None and intent.limit_price != tp:
            return "oco limit_price must equal take_profit"
    elif (kind in (OrderType.LIMIT, OrderType.STOP_LIMIT)) != (intent.limit_price is not None):
        return "limit_price is required only for limit and stop_limit entries"
    if (kind in (OrderType.STOP, OrderType.STOP_LIMIT)) != (intent.stop_price is not None):
        return "stop_price is required only for stop and stop_limit entries"

    market = market_price if _positive(market_price) else None
    if market is None and (oco or kind is OrderType.MARKET):
        return "a current market price is required to validate the linked exits"
    sell_exit = intent.side is Side.SELL if oco else intent.side is Side.BUY
    # A stop-limit entry has separate trigger and limit fields. Its limit bounds
    # the entry price. Neither field represents the protective stop of the exit.
    base = tp if oco else intent.limit_price or intent.stop_price or market
    if not oco and tp is not None and (tp <= base if sell_exit else tp >= base):
        return f"take_profit must be {'above' if sell_exit else 'below'} the entry price"
    if stop is None:
        return None

    # Decimal subtraction keeps exactly one cent legal at binary float boundaries.
    for name, price in (("take_profit" if oco else "entry price", base),
                        ("current market price", market)):
        if price is None:
            continue
        gap = Decimal(str(price)) - Decimal(str(stop))
        if (gap if sell_exit else -gap) < Decimal("0.01"):
            return f"stop_loss must be at least $0.01 {'below' if sell_exit else 'above'} {name}"
    if stop_limit is not None and (stop_limit > stop if sell_exit else stop_limit < stop):
        return f"stop_loss_limit must be {'at or below' if sell_exit else 'at or above'} stop_loss"
    return None
