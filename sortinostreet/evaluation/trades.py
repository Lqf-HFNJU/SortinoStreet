"""Round-trip trade statistics — FIFO matching over a run's own recorded fills.

Win rate and profit factor describe closed trades separately from the daily equity curve.
Both modes use the same offline calculation, including recorded splits and option settlement.
Win rate excludes exact scratches and counts matched FIFO portions, not distinct orders.

This is not a tax lot ledger: positions held before the run began are unknown here, so a
closing fill without a recorded entry opens the opposite lot rather than inventing a basis."""
from __future__ import annotations

import math
from collections import defaultdict, deque
from datetime import datetime

from sortinostreet.core.symbols import OCC_SYMBOL


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def contract_multiplier(fill: dict) -> int:
    """Options are quoted per share but deliver 100. Omit it and option P&L is 100x off."""
    symbol = str(fill.get("symbol") or "").strip().upper()
    if fill.get("asset_class") == "us_option" or OCC_SYMBOL.fullmatch(symbol):
        return 100
    return 1


def _chronological_fills(fills) -> list[dict]:
    """Sort dated buy/sell fills stably; reject ambiguous mixtures of dated and undated fills."""
    selected = [f for f in fills if isinstance(f, dict) and f.get("side") in ("buy", "sell")]
    present = [bool(fill.get("filled_at")) for fill in selected]
    if not any(present):
        return selected
    if not all(present):
        raise ValueError("cannot FIFO-match a mixture of dated and undated executions")
    dated = []
    for fill in selected:
        value = fill["filled_at"]
        if not isinstance(value, str):
            raise ValueError("filled_at must be an ISO8601 timestamp")
        try:
            at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("filled_at must be an ISO8601 timestamp") from exc
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("filled_at must include a UTC offset")
        sequence = fill.get("fill_sequence")
        dated.append((at, sequence if sequence is not None else -1, fill))
    # Keep recorded order for simultaneous fills without sequence numbers.
    dated.sort(key=lambda item: item[:2])
    return [fill for _, _, fill in dated]


def _event_time(value, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} requires an ISO8601 timestamp")
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} requires an ISO8601 timestamp") from exc
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError(f"{name} must include a UTC offset")
    return at


def _lot_key(symbol: str) -> str:
    normalized = symbol.strip().upper()
    return normalized.removeprefix("O:") if OCC_SYMBOL.fullmatch(normalized) else symbol


def _inventory_action(action: dict) -> dict | None:
    kind = action.get("kind")
    operation = action.get("action")
    settlements = ("exercise", "assignment", "expire_worthless")
    if kind != "split" and kind not in ("exercise", "assignment") and operation not in settlements:
        return None
    identity = action.get("event_id")
    if not isinstance(identity, str) or not identity:
        raise ValueError("inventory action requires event_id")
    at = _event_time(action.get("effective_at"), "inventory action effective_at")
    result = {"event_id": identity, "at": at}
    if kind == "split":
        symbol = action.get("symbol")
        ratio = _number(action.get("ratio"))
        if not isinstance(symbol, str) or not symbol or ratio is None or ratio <= 0:
            raise ValueError("split requires symbol and a finite positive ratio")
        if action.get("cash_delta", 0) != 0:
            raise ValueError("split cash-in-lieu requires explicit lot-level closing executions")
        return {**result, "kind": "split", "symbol": _lot_key(symbol), "ratio": ratio}
    if operation is None and kind in ("exercise", "assignment"):
        operation = kind
    if operation not in settlements:
        raise ValueError("option settlement action must be exercise, assignment, or expire_worthless")
    occ, underlying = action.get("occ"), action.get("underlying")
    if not isinstance(occ, str) or not OCC_SYMBOL.fullmatch(occ):
        raise ValueError("option settlement requires an OCC symbol")
    body = occ.removeprefix("O:")
    if underlying != body[:-15]:
        raise ValueError("option settlement underlying disagrees with OCC symbol")
    shares, strike = _number(action.get("shares")), _number(action.get("strike"))
    if shares is None or strike is None or strike < 0:
        raise ValueError("option settlement requires finite shares and a nonnegative strike")
    if not math.isclose(strike, int(body[-8:]) / 1000, rel_tol=0, abs_tol=1e-9):
        raise ValueError("option settlement strike disagrees with OCC symbol")


    supplied = action.get("expiry_qty")
    qty = _number(supplied) if supplied is not None else None
    if supplied is not None and (qty is None or qty <= 0):
        raise ValueError("expiry_qty must be finite and positive")
    if operation == "expire_worthless":
        if shares != 0:
            raise ValueError("worthless expiration cannot deliver underlying shares")
    else:
        expected_positive = ((operation == "exercise" and body[-9] == "C")
                             or (operation == "assignment" and body[-9] == "P"))
        if not shares or (shares > 0) != expected_positive:
            raise ValueError("share delivery sign disagrees with option type and settlement action")
        delivered_qty = abs(shares) / 100
        if qty is not None and not math.isclose(qty, delivered_qty, rel_tol=0, abs_tol=1e-9):
            raise ValueError("expiry_qty disagrees with the 100-share contract deliverable")
        qty = delivered_qty
    return {**result, "kind": "option_settlement", "operation": operation,
            "occ": body, "underlying": underlying, "shares": shares,
            "strike": strike, "expiry_qty": qty}


def _inventory_events(corporate_actions, fills) -> list[dict]:
    """Merge inventory actions with settlement feedback, applying each event exactly once."""
    if corporate_actions is None:
        corporate_actions = []
    if not isinstance(corporate_actions, (list, tuple)):
        raise ValueError("corporate_actions must be a list")
    events = {}
    for action in corporate_actions:
        if not isinstance(action, dict):
            raise ValueError("corporate action must be an object")
        event = _inventory_action(action)
        if event is None:
            continue
        if event["event_id"] in events:
            raise ValueError("duplicate inventory event_id")
        events[event["event_id"]] = event


    # A settlement can be recorded both as a corporate action and as fill feedback.
    mirrors = set()
    for fill in fills:
        if not isinstance(fill, dict) or fill.get("side") != "exercise":
            continue
        operation = fill.get("status")
        if operation not in ("exercise", "assignment", "expire_worthless"):
            continue
        action = {"kind": "exercise", "action": operation, "event_id": fill.get("id"),
                  "effective_at": fill.get("filled_at"), "occ": fill.get("symbol"),
                  "underlying": fill.get("underlying"), "shares": fill.get("filled_qty"),
                  "strike": fill.get("filled_avg_price"), "expiry_qty": fill.get("expiry_qty")}
        event = _inventory_action(action)
        identity = event["event_id"]
        if identity in mirrors:
            raise ValueError("duplicate settlement fill-feedback id")
        mirrors.add(identity)
        if identity in events:
            original = events[identity]
            for key, value in event.items():
                if key == "expiry_qty" and value is None:
                    continue
                if original.get(key) != value:
                    raise ValueError("settlement feedback conflicts with its corporate action")
        else:
            events[identity] = event
    return sorted(events.values(), key=lambda e: (e["at"], e["kind"] != "split"))


def match_fifo(fills, *, corporate_actions=None) -> tuple[list[dict], dict]:
    """FIFO-match by execution time and broker sequence, preserving unresolved ties.

    Splits adjust open quantity and unit cost. Option settlement consumes option inventory
    and moves delivered shares at the strike without counting a settlement as an agent trade.
    Undated fills keep recorded order when no inventory actions require timestamps."""
    if not isinstance(fills, (list, tuple)):
        raise ValueError("fills must be a list")
    lots: dict[str, deque] = defaultdict(deque)
    symbols = {}
    trades: list[dict] = []
    events = deque(_inventory_events(corporate_actions, fills))
    ordered = _chronological_fills(fills)
    if events and any(not fill.get("filled_at") for fill in ordered):
        raise ValueError("inventory-adjusted FIFO requires dated executions")

    def move(symbol, side, qty, price, multiplier, *, record):
        remaining = qty
        key = _lot_key(symbol)
        symbols.setdefault(key, symbol)
        queue = lots[key]
        while remaining > 1e-9 and queue and queue[0]["side"] != side:
            open_lot = queue[0]
            matched = min(remaining, open_lot["qty"])
            if record:
                direction = 1.0 if open_lot["side"] == "buy" else -1.0
                trades.append({
                    "symbol": symbol, "entry_side": open_lot["side"],
                    "entry_price": round(open_lot["price"], 4), "exit_price": round(price, 4),
                    "qty": round(matched, 4),
                    "pnl": round((price - open_lot["price"]) * matched * direction * multiplier, 4),
                })
            open_lot["qty"] -= matched
            remaining -= matched
            if open_lot["qty"] <= 1e-9:
                queue.popleft()
        if remaining > 1e-9:
            queue.append({"side": side, "price": price, "qty": remaining})

    def apply(event):
        if event["kind"] == "split":
            for lot in lots[event["symbol"]]:
                lot["qty"] *= event["ratio"]
                lot["price"] /= event["ratio"]
                if not math.isfinite(lot["qty"]) or not math.isfinite(lot["price"]):
                    raise ValueError("split-adjusted lot exceeds finite numeric range")
            return
        option_lots = lots[event["occ"]]
        quantity = event["expiry_qty"]
        operation = event["operation"]
        if option_lots and operation != "expire_worthless":
            expected_side = "buy" if operation == "exercise" else "sell"
            if option_lots[0]["side"] != expected_side:
                raise ValueError("option settlement side conflicts with recorded option inventory")
        if quantity is None:
            # Expiration feedback without a quantity expires the whole option lot.

            option_lots.clear()
        else:
            while quantity > 1e-9 and option_lots:
                removed = min(quantity, option_lots[0]["qty"])
                option_lots[0]["qty"] -= removed
                quantity -= removed
                if option_lots[0]["qty"] <= 1e-9:
                    option_lots.popleft()
        shares = event["shares"]
        if shares:
            move(event["underlying"], "buy" if shares > 0 else "sell",
                 abs(shares), event["strike"], 1, record=False)

    for fill in ordered:
        if events:
            at = _event_time(fill["filled_at"], "filled_at")
            while events and events[0]["at"] <= at:
                apply(events.popleft())
        qty = _number(fill.get("filled_qty"))
        price = _number(fill.get("filled_avg_price"))
        symbol = fill.get("symbol")
        if not symbol or qty is None or qty <= 0 or price is None or price < 0:
            continue
        move(symbol, fill["side"], qty, price, contract_multiplier(fill), record=True)
    while events:
        apply(events.popleft())
    remaining = {}
    for key, queue in lots.items():
        remaining[symbols.get(key, key)] = [
            (lot["qty"] if lot["side"] == "buy" else -lot["qty"], lot["price"])
            for lot in queue
        ]
    return trades, remaining


def round_trips(fills, *, corporate_actions=None) -> list[dict]:
    """Return the realized FIFO matches for a sequence of executions."""
    return match_fifo(fills, corporate_actions=corporate_actions)[0]


def trade_stats(fills, *, corporate_actions=None) -> dict:
    return summarize_trips(round_trips(fills, corporate_actions=corporate_actions))


def summarize_trips(trades: list[dict]) -> dict:
    """Closed-trade statistics for the run card. Always defined, whatever the run's length.

    Gross of fees: the equity curve already carries them, and a per-round-trip fee split would
    have to invent an allocation across partial fills.

    `profit_factor` is None when there were no losses — an unbounded ratio is not a number, and
    `profit_factor_unbounded` distinguishes "no losses yet" from "no trades at all"."""
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] < 0]
    gross_profit = math.fsum(wins)
    gross_loss = abs(math.fsum(losses))
    decided = len(wins) + len(losses)  # Exclude exact scratches from the win rate.
    return {
        "n_round_trips": len(trades),
        "n_wins": len(wins),
        "n_losses": len(losses),

        # Fraction, not percent; order counts are reported separately.
        "trade_win_rate": len(wins) / decided if decided else None,
        "realized_total": round(math.fsum(t["pnl"] for t in trades), 4),
        "avg_win": round(gross_profit / len(wins), 4) if wins else None,
        "avg_loss": round(gross_loss / len(losses), 4) if losses else None,
        "largest_win": round(max(wins), 4) if wins else None,
        "largest_loss": round(min(losses), 4) if losses else None,
        "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss else None,
        "profit_factor_unbounded": bool(gross_profit and not gross_loss),
    }


def fills_from_trace(trace) -> list[dict]:
    """Collect window executions, excluding recovery records."""
    out = []
    for row in trace if isinstance(trace, (list, tuple)) else []:
        if not isinstance(row, dict):
            continue
        for fill in row.get("fills") or []:
            if isinstance(fill, dict) and not fill.get("recovered_at") \
                    and fill.get("record_kind") != "recovery":
                out.append(fill)
    return out


def execution_ids(fills, previous_activity_ids=()) -> tuple[set[str], set[str]]:
    """Validate buy/sell executions and return their order and fill IDs."""
    orders = set()
    activity_ids = set()
    for fill in fills:
        if not isinstance(fill, dict) or fill.get("side") not in ("buy", "sell"):
            continue
        order_id = fill.get("order_id")
        if not isinstance(order_id, str) or not order_id.strip():
            raise ValueError("buy/sell execution lacks order_id")
        activity_id = fill.get("id")
        if not isinstance(activity_id, str) or not activity_id.strip():
            raise ValueError("execution id must be a nonempty string")
        if activity_id in activity_ids or activity_id in previous_activity_ids:
            raise ValueError("duplicate execution activity id")
        activity_ids.add(activity_id)
        orders.add(order_id)
    return orders, activity_ids


def execution_counts(fills) -> dict:
    """Count distinct filled orders and individual fill activities, excluding inventory actions."""
    orders, activity_ids = execution_ids(fills)
    return {"num_trades": len(orders), "fill_activity_count": len(activity_ids)}


def corporate_actions_from_trace(trace) -> list[dict]:
    """Collect recorded inventory actions for the same scored windows as the fills."""
    return [action for row in trace if isinstance(row, dict)
            for action in (row.get("corporate_actions") or [])]
