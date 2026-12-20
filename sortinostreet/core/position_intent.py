"""Validate order direction and inventory available to closing orders."""
from __future__ import annotations

from sortinostreet.core.models import Order, OrderClass, OrderIntent, OrderStatus, PositionIntent, Side

_WORKING = {OrderStatus.PENDING, OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED}
_CLOSING = {PositionIntent.SELL_TO_CLOSE, PositionIntent.BUY_TO_CLOSE}


def reserved_reducing_qty(orders: list[Order], symbol: str, side: Side, *,
                          inventory: float | None = None) -> float:
    """Count unfilled, active orders once, using the largest leg of each OCO group."""
    groups: dict[tuple[str, str], float] = {}
    seen: set[str] = set()
    for order in orders:
        raw = order.raw or {}
        if (order.id in seen or order.symbol != symbol or order.side != side
                or order.status not in _WORKING or not raw.get("active", True)):
            continue
        seen.add(order.id)
        # The fill price determines the share quantity. A pending dollar order
        # can consume all remaining inventory, so a second explicit close must wait.
        if inventory is not None and raw.get("notional") and not order.qty:
            return inventory
        remaining = max(0.0, order.qty - order.filled_qty)
        group = raw.get("group")
        key = ("oco", str(group)) if group else ("order", order.id)
        groups[key] = max(groups.get(key, 0.0), remaining)
    return sum(groups.values())


def linked_order_rejection(intent: OrderIntent, held: float, orders: list[Order]) -> str | None:
    """Check linked equity orders without restricting independent buys or sells."""
    if intent.order_class is OrderClass.SIMPLE:
        return None
    closing_inventory = held if intent.side is Side.SELL else -held
    if intent.order_class is OrderClass.OCO:
        if closing_inventory <= 1e-9:
            direction = "long" if intent.side is Side.SELL else "short"
            return f"OCO {intent.side.value} requires an existing {direction} position in {intent.symbol}"
        reserved = reserved_reducing_qty(orders, intent.symbol, intent.side,
                                          inventory=closing_inventory)
        available = max(0.0, closing_inventory - reserved)
        # A dollar exit is checked again at its actual execution price. Reserve
        # the remaining shares for it without committing a quote-based size.
        if available <= 1e-9 or (intent.qty is not None and intent.qty > available + 1e-9):
            return (f"OCO exceeds available quantity in {intent.symbol}: {available:g} available, "
                    f"{reserved:g} reserved by working orders")
    elif closing_inventory > 1e-9 and intent.qty is not None and intent.qty <= closing_inventory + 1e-9:
        return (f"{intent.order_class.value} requires an entry in {intent.symbol}. "
                "Use a simple order to reduce a position or OCO to attach exits.")
    return None


def position_intent_rejection(intent: OrderIntent, held: float,
                              orders: list[Order] = ()) -> str | None:
    """Return why an explicit open/close intent is invalid, or None when valid."""
    if intent.position_intent is None:
        return None
    pi = PositionIntent(intent.position_intent)
    want = Side.BUY if pi in (PositionIntent.BUY_TO_OPEN, PositionIntent.BUY_TO_CLOSE) else Side.SELL
    if intent.side != want:
        return f"{pi.value} must be a {want.value} order, got {intent.side.value}"
    if pi not in _CLOSING:
        return None
    direction = "long" if pi is PositionIntent.SELL_TO_CLOSE else "short"
    inventory = held if pi is PositionIntent.SELL_TO_CLOSE else -held
    if inventory <= 1e-9:
        return f"{pi.value} {intent.symbol}: no {direction} position to close (held {held:g})"
    qty = intent.qty or 0.0
    reserved = reserved_reducing_qty(orders, intent.symbol, want, inventory=inventory)
    available = max(0.0, inventory - reserved)
    if qty > available + 1e-9:
        return (f"{pi.value} {qty:g} exceeds available {direction} {available:g} in "
                f"{intent.symbol} (held {inventory:g}, reserved by working orders {reserved:g})")
    return None
