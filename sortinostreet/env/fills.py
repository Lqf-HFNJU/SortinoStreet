"""Per-run execution tracking, independent of fees and of the account/position ledger."""
from __future__ import annotations

import math
from datetime import datetime

from sortinostreet.core.symbols import OCC_SYMBOL


def simulated_fill_key(fill: dict) -> tuple:
    """Order by bar, keeping earlier unsequenced events stable before numbered executions."""
    stamp = fill.get("filled_at")
    sequence = fill.get("fill_sequence")
    return (not stamp, datetime.fromisoformat(stamp) if stamp else datetime.min,
            sequence if sequence is not None else -1)


class FillTracker:
    def __init__(self, started_at: datetime) -> None:
        self.started_at = started_at
        self._event_ids: set[str] = set()
        self._orders: dict[str, tuple[float, float]] = {}

    def state(self) -> dict:
        return {"started_at": self.started_at.isoformat(),
                "event_ids": sorted(self._event_ids),
                "orders": {k: list(v) for k, v in self._orders.items()}}

    def restore(self, state: dict) -> None:
        if not isinstance(state, dict) or state.keys() != {"started_at", "event_ids", "orders"}:
            raise ValueError("fill tracker checkpoint must contain started_at, event_ids, and orders")
        if not isinstance(state["started_at"], str):
            raise ValueError("invalid fill tracker start timestamp")
        started_at = datetime.fromisoformat(state["started_at"])
        event_ids = state["event_ids"]
        if not isinstance(event_ids, list) or any(not isinstance(eid, str) or not eid for eid in event_ids):
            raise ValueError("invalid fill tracker event IDs")
        if not isinstance(state["orders"], dict):
            raise ValueError("invalid fill tracker orders")
        orders = {}
        for oid, progress in state["orders"].items():
            if (not isinstance(oid, str) or not oid or not isinstance(progress, list) or len(progress) != 2
                    or any(type(n) not in (int, float) or not math.isfinite(n) or n < 0 for n in progress)
                    or progress[0] == 0):
                raise ValueError("invalid cumulative fill quantity or notional in checkpoint")
            orders[oid] = tuple(progress)
        self.started_at, self._event_ids, self._orders = started_at, set(event_ids), orders

    def collect(self, broker, until: datetime) -> list[dict]:
        get_events = getattr(broker, "get_fill_events", None)
        events = (get_events(after=self.started_at, until=until)
                  if callable(get_events) else None)
        if events is not None:
            # Re-query the short run's full interval: an execution may be published late, so a
            # timestamp high-water mark alone can lose it. Stable activity IDs make this
            # idempotent, including several partial executions at the same timestamp.
            if not isinstance(events, list):
                raise ValueError("fill events must be a list")
            pending = set()
            out = []
            for event in events:
                eid = str(event.get("id") or "")
                if not eid:
                    raise ValueError("execution is missing its stable ID")
                if eid not in self._event_ids and eid not in pending:
                    out.append(dict(event))
                    pending.add(eid)
            self._event_ids.update(pending)
            return out

        # The simulator exposes every child order separately. Track cumulative quantity AND
        # notional, rather than once/order: partial -> partial -> cancelled still has executions.
        # Commit tracking only after the entire read succeeds, so a bad response can be retried.
        orders = broker.get_orders(open_only=False)
        simulated = getattr(broker, "simulated", False)
        progress = dict(self._orders)
        out = []
        for order in orders:
            oid = str(order.id or "")
            qty = float(order.filled_qty or 0)
            if not math.isfinite(qty) or qty < 0:
                raise ValueError("invalid cumulative filled quantity")
            if not qty:
                continue
            # A filled option can have a zero premium. Missing and negative prices
            # remain unavailable; zero-priced equities are not accepted as executions.
            zero_premium = bool(OCC_SYMBOL.fullmatch(str(order.symbol)))
            price = (float(order.filled_avg_price)
                     if order.filled_avg_price is not None else math.nan)
            if (not oid or not math.isfinite(price) or price < 0
                    or (price == 0 and not zero_premium)):
                raise ValueError("filled order is missing its ID or execution price")
            notional = qty * price
            prev_qty, prev_notional = progress.get(oid, (0.0, 0.0))
            if qty < prev_qty - 1e-9:
                raise ValueError("cumulative filled quantity moved backwards")
            if qty <= prev_qty:
                continue
            delta_qty = qty - prev_qty
            delta_price = (notional - prev_notional) / delta_qty
            if (not math.isfinite(delta_price) or delta_price < 0
                    or (delta_price == 0 and not zero_premium)):
                raise ValueError("invalid incremental execution price")
            event = {"id": f"{oid}:{qty:.12g}", "order_id": oid,
                     "symbol": order.symbol,
                     "side": getattr(order.side, "value", str(order.side)),
                     "filled_qty": delta_qty, "filled_avg_price": delta_price,
                     "status": getattr(order.status, "value", str(order.status))}
            if order.filled_at is not None:
                event["filled_at"] = order.filled_at.isoformat()
            if simulated:
                sequence = (getattr(order, "raw", None) or {}).get("fill_sequence")
                if sequence is not None:
                    event["fill_sequence"] = sequence
            out.append(event)
            progress[oid] = (qty, notional)
        if simulated:
            # The simulator stores orders in submission order.
            out.sort(key=simulated_fill_key)
        self._orders = progress
        return out
