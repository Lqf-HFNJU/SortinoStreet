"""Order-placement and position-management tools.

place_equity_order accepts share quantity or notional for stocks and ETFs, plus
bracket, OCO, OTO, and trailing-stop parameters. place_option_order accepts an OCC
symbol, whole-contract quantity, and position_intent for a single option leg.
Multi-leg strategies are composed from individual option orders.

Apply lot-size handling and market-rule checks before broker submission.
Return structured rejections for invalid orders."""
from __future__ import annotations

import logging
import re
from dataclasses import replace

from sortinostreet.core.advanced_orders import advanced_order_rejection, needs_advanced_market_price
from sortinostreet.core.broker import PaperReconciliationError
from sortinostreet.core.models import (
    Order, OrderClass, OrderIntent, OrderStatus, OrderType, PositionIntent, Side, TimeInForce,
)
from sortinostreet.core.position_intent import linked_order_rejection, position_intent_rejection
from sortinostreet.core.symbols import normalize_symbol
from sortinostreet.tools.advisories import order_advisories
from sortinostreet.tools.context import BenchContext, order_to_dict
from sortinostreet.tools.options import contract_error

log = logging.getLogger(__name__)


def _clean(e: Exception) -> str:
    """Strip pydantic 'see also' URL + [type=...] noise that's useless to the agent."""
    msg = re.sub(r"\s*For further information visit https?://errors\.pydantic\.dev\S*", "", str(e))
    msg = re.sub(r"\s*\[type=[^\]]*\]", "", msg)
    return msg.strip()


def _intent_for_estimate(ctx: BenchContext, intent: OrderIntent) -> OrderIntent:
    """Add an available price to a copy of the intent for value-based fee estimates.

    Market orders have no limit_price. A quote supplies the price needed for SEC
    sell fees and premium-based option fees. Option sell notional is
    premium × 100 × qty; at a SEC rate of 0.0000206 its fee is
    0.0000206 × premium × 100 × qty. Actual fees use the configured schedule and
    execution prices. Return the original intent if the quote cannot be fetched
    or priced."""
    if intent.limit_price is not None:
        return intent
    is_option = intent.symbol.startswith("O:")
    if is_option and ctx.option_data is None:
        return intent

    # Catch provider failures around the quote request only; arithmetic errors
    # should propagate. Include the symbol in the lookup-failure log.
    now = ctx.clock.now()
    try:
        q = (ctx.option_data.get_option_quote(intent.symbol, as_of=now) if is_option
             else ctx.market_data.get_quote(intent.symbol, as_of=now))
    except Exception as e:
        log.warning("fee preview for %s: no quote (%s: %s) — estimating without a price",
                    intent.symbol, type(e).__name__, e)
        return intent

    if is_option:
        price = getattr(q, "last", None)
        if not price:
            bid, ask = getattr(q, "bid", None), getattr(q, "ask", None)
            price = (bid + ask) / 2 if (bid and ask) else (bid or ask)
    else:
        price = getattr(q, "last", None) or getattr(q, "ask", None) or getattr(q, "bid", None)
    return replace(intent, limit_price=float(price)) if price else intent


def _check_position_intent(ctx: BenchContext, intent: OrderIntent) -> str | None:
    """Validate an option order's position_intent against holdings and working orders; returns a rejection
    reason, or None if consistent (equity orders carry no position_intent).
      - Every position_intent must match the order side.
      - *_to_close: must hold the OPPOSITE side and not exceed the quantity still available
        after working orders (buy_to_close closes a short, sell_to_close closes a long)."""
    if intent.position_intent is None:
        return None
    # held qty is SIGNED: negative = short
    held = next((p.qty for p in ctx.broker.get_positions() if p.symbol == intent.symbol), 0.0)
    closing = intent.position_intent in (PositionIntent.SELL_TO_CLOSE, PositionIntent.BUY_TO_CLOSE)
    orders = ctx.broker.get_orders(open_only=True) if closing else ()
    return position_intent_rejection(intent, held, orders)


def _submit(ctx: BenchContext, intent: OrderIntent) -> dict:
    """Apply lot handling and market rules, then submit to the broker immediately.

    The broker owns matching and settlement. Record the submission outcome in the
    current execution ledger and return it with advisories and a fee estimate."""
    ledger = ctx.execution
    advisories = []

    def _reject(reason: str) -> dict:
        if ledger is not None:
            ledger.rejects.append({"symbol": intent.symbol, "reason": reason})
        return {"status": "rejected", "reason": reason, "advisories": advisories}

    if ctx.mode == "backtest" and intent.extended_hours:
        return _reject("Backtests support regular-session trading only. Omit extended_hours.")
    # Check the instrument before advisories can request quotes or account data.
    symbol = normalize_symbol(intent.symbol)
    if not symbol:
        return _reject("symbol is required — pick one from get_universe.")
    if symbol != intent.symbol:
        intent = replace(intent, symbol=symbol)
    is_option = symbol.startswith("O:")
    if is_option and intent.position_intent is None:
        return _reject(f"{symbol} is an option. Use place_option_order with position_intent.")
    if intent.position_intent is not None:
        if (err := contract_error(ctx, symbol)) is not None:
            return _reject(f"{err['error']}. Choose an OCC contract from query_options.")
    elif ctx.universe and symbol not in {s.upper() for s in ctx.universe}:
        return _reject(f"{symbol} is not in the tradable universe. Pick a symbol from get_universe.")
    # CONTRACT EXISTENCE (options, both modes): the underlying may be in-universe, but the
    # specific OCC (strike/expiry) must be a real, listed, unexpired contract. A real broker
    # rejects a fabricated / expired / not-yet-listed OCC synchronously; do the same rather than
    # accept a zombie order that never fills.
    if is_option and ctx.option_data is not None:
        try:
            exists = ctx.option_data.contract_exists(intent.symbol, as_of=ctx.market_now())
        except Exception as e:
            # fail-open so a data hiccup never blocks trading — but LOG it: a raising
            # contract_exists silently reopens the not-yet-listed leak, with no other signal.
            log.warning("contract_exists check failed for %s (fail-open, order allowed): %s",
                        intent.symbol, e)
            exists = True
        if not exists:
            return _reject(f"option contract {intent.symbol} is not listed/tradable at this time — "
                           f"discover valid strikes/expiries via get_derivatives.")
    # Require the price used by each order type. For OCO orders, the take-profit
    # limit supplies the parent limit price; its two exits use their own prices.
    if (intent.order_class is OrderClass.OCO and intent.limit_price is None
            and intent.take_profit_limit is not None):
        intent = replace(intent, limit_price=intent.take_profit_limit)
    if intent.order_type is OrderType.LIMIT and intent.limit_price is None:
        return _reject("limit order requires limit_price")
    if intent.order_type is OrderType.STOP and intent.stop_price is None:
        return _reject("stop order requires stop_price")
    if intent.order_type is OrderType.STOP_LIMIT and (intent.stop_price is None or intent.limit_price is None):
        return _reject("stop_limit order requires both stop_price and limit_price")

    simulated = getattr(ctx.broker, "simulated", False)
    paper_linked = intent.order_class is not OrderClass.SIMPLE and not simulated
    market_price = None
    preview = intent
    if paper_linked:
        # The simulator uses its own decision mark. Paper checks use the same
        # quote for exit validation, affordability and the optional fee preview.
        if needs_advanced_market_price(intent):
            try:
                quote = ctx.market_data.get_quote(symbol, as_of=ctx.clock.now())
                market_price = getattr(quote, "last", None)
            except Exception as exc:
                log.warning("linked order quote unavailable for %s (%s)", symbol, type(exc).__name__)
        reason = advanced_order_rejection(intent, market_price)
        if reason:
            return _reject(reason)
        if intent.limit_price is None and market_price is not None:
            preview = replace(intent, limit_price=market_price)
    advisories = order_advisories(ctx, preview)

    if intent.qty is not None:
        rounded = ctx.rules.round_size(intent.symbol, intent.qty)
        if rounded <= 0:
            return _reject(f"qty {intent.qty} rounds to 0 after lot/contract-size rounding")
        if rounded != intent.qty:
            intent = replace(intent, qty=rounded)
    # options trade only in WHOLE contracts and at LEGAL price ticks — Alpaca REJECTS these, it
    # does not silently round. Reject here too, so paper and backtest behave identically and the
    # agent gets an actionable reason instead of a quietly-altered order.
    if is_option and hasattr(ctx.rules, "is_whole_contracts"):
        if intent.qty is not None and not ctx.rules.is_whole_contracts(intent.qty):
            return _reject(f"option quantity must be a whole number of contracts, got {intent.qty:g} "
                           f"— options can't be traded fractionally.")
        for label, price in (("limit_price", intent.limit_price), ("stop_price", intent.stop_price)):
            if price is not None and not ctx.rules.is_valid_option_price(price):
                tick = ctx.rules.option_price_tick(price)
                return _reject(f"option {label} {price:g} is not a legal price increment — options "
                               f"priced {'below' if price < 3 else 'at/above'} $3.00 trade in "
                               f"${tick:.2f} ticks. Round to a valid tick and retry.")
    # position_intent must match the order side and holdings still available after working orders.
    # Closing orders cannot consume inventory already reserved by another pending exit.
    # Without this a mislabeled sell_to_close silently opens a naked short.
    pi_reason = _check_position_intent(ctx, intent)
    if pi_reason:
        return _reject(pi_reason)
    positions = ctx.broker.get_positions()
    if paper_linked:
        held = next((p.qty for p in positions if p.symbol == symbol), 0.0)
        working = ctx.broker.get_orders(open_only=True) if intent.order_class is OrderClass.OCO else []
        reason = linked_order_rejection(intent, held, working)
        if reason:
            return _reject(reason)
    ok, reason = ctx.rules.can_execute(intent, positions, ctx.clock)
    if not ok:
        return _reject(reason)

    try:
        order = ctx.broker.submit_order(intent)
    except PaperReconciliationError as exc:
        return {"status": "unconfirmed", "reason": str(exc), "symbol": intent.symbol}
    except ValueError as exc:
        if not simulated:
            raise
        return _reject(_clean(exc))
    if ledger is not None:
        ledger.placed.append(intent)
        # Fee accounting belongs to broker settlement. This submission path records
        # orders and exposes estimates without charging fills.
    od = order_to_dict(order)
    # FEE PREVIEW for the agent. Does NOT write the ledger; real cost settles on actual fills.
    est_cost = None
    if ctx.cost_model is not None and order.status is not OrderStatus.REJECTED:
        try:
            estimate_intent = preview if paper_linked else _intent_for_estimate(ctx, intent)
            est_cost = ctx.cost_model.estimate(estimate_intent, order)
        except Exception:
            est_cost = None
    if order.status is OrderStatus.REJECTED:
        if ledger is not None:
            ledger.rejects.append({"symbol": intent.symbol,
                                   "reason": order.raw.get("error", "broker rejected")})
        reason = order.raw.get("error", "broker rejected")
        # Append a "how to fix" hint for the common rejections: the agent must be able to act on
        # the next call from `reason` alone, without re-reading tool descriptions.
        low = reason.lower()
        if "not found" in low or "not exist" in low:
            if intent.position_intent is not None:    # option: OCC came from somewhere
                reason += (" — verify the OCC symbol is current/tradable; "
                           "get fresh contracts from get_derivatives + query_options.")
            else:
                reason += (" — verify the ticker symbol; for equity it's case-insensitive but "
                           "must be a current ticker (e.g. AAPL, SPY).")
        elif "shortable" in low or "short" in low:
            reason += (" — if you don't already hold this name, the broker won't let you "
                       "open a short here; close existing longs first or pick another symbol.")
        result = {"status": "rejected", "reason": reason, "order": od}
    else:
        if ledger is not None:
            ledger.fills.append(od)
        result = {"status": "submitted", "order": od,
                  "note": "accepted by the broker and being worked — the fill settles shortly "
                          "after, so a check right now may still show it unfilled. That's expected; "
                          "the order is in hand. See fills once settled via "
                          "get_account_status(view=['positions'] or ['all_orders'])."}
        if est_cost is not None:
            result["estimated_cost"] = est_cost
            result["estimated_cost_note"] = ("preview for a full fill at the current/limit price. "
                                              "Actual cost is charged only on real filled qty; "
                                              "unfilled orders cost nothing.")
    if advisories:
        result["advisories"] = advisories
    return result


def place_equity_order(
    ctx: BenchContext,
    symbol: str,
    side: str,
    description: str | None = None,
    qty: float | None = None,
    notional: float | None = None,
    order_type: str = "market",
    limit_price: float | None = None,
    stop_price: float | None = None,
    time_in_force: str = "day",
    extended_hours: bool = False,
    order_class: str = "simple",
    take_profit: float | None = None,
    stop_loss: float | None = None,
    stop_loss_limit: float | None = None,
    trail_price: float | None = None,
    trail_percent: float | None = None,
) -> dict:
    """Place a stock/ETF order. Exactly one of qty or notional.

    ADVANCED (optional; omit for a plain order — see the advanced-orders skill):
      order_class='bracket' + take_profit + stop_loss  → entry with auto profit/loss exits
      order_class='oto'     + (take_profit OR stop_loss) → entry that triggers one exit
      order_class='oco'     + take_profit + stop_loss   → two exits on an EXISTING position
      order_type='trailing_stop' + (trail_price OR trail_percent) → trailing exit
    """
    # Treat zero-valued optional numeric parameters as unset. Positive quantities
    # and prices are validated by the order model and market rules.
    if notional == 0:
        notional = None
    limit_price = limit_price or None
    stop_price = stop_price or None
    take_profit = take_profit or None
    stop_loss = stop_loss or None
    stop_loss_limit = stop_loss_limit or None
    trail_price = trail_price or None
    trail_percent = trail_percent or None
    if qty == 0 and notional is None:
        qty = None                      # 0 shares with no notional is "unspecified", not a 0-share order
    try:
        intent = OrderIntent(
            symbol=symbol,
            side=Side(side.lower()),
            qty=qty,
            notional=notional,
            order_type=OrderType(order_type.lower()),
            limit_price=limit_price,
            stop_price=stop_price,
            time_in_force=TimeInForce(time_in_force.lower()),
            extended_hours=bool(extended_hours),
            description=description,
            order_class=OrderClass(order_class.lower()),
            take_profit_limit=take_profit,
            stop_loss_stop=stop_loss,
            stop_loss_limit=stop_loss_limit,
            trail_price=trail_price,
            trail_percent=trail_percent,
        )
    except (ValueError, KeyError) as e:
        # Translate domain validation names to the model-visible parameters.
        # OrderIntent uses take_profit_limit and stop_loss_stop; the tool schema
        # uses take_profit and stop_loss.
        reason = f"invalid order: {_clean(e)}".replace(
            "take_profit_limit", "take_profit").replace("stop_loss_stop", "stop_loss")
        # Explain that trailing_stop is an order_type, not an order_class.
        if "trailing_stop" in (order_class or "").lower():
            reason = ("invalid order: 'trailing_stop' is an order_TYPE, not an order_class. Use "
                      "order_type='trailing_stop' with trail_percent or trail_price (and leave "
                      "order_class off) — a trailing stop is a standalone exit, so it takes no "
                      "take_profit/stop_loss legs.")
            return {"status": "rejected", "reason": reason}
        # Distinguish order_class from order_type and standalone stop_price from
        # advanced-order stop_loss parameters in validation responses.
        if (order_class or "simple").lower() == "simple" and stop_loss is not None \
                and take_profit is None:
            return {"status": "rejected", "reason": (
                "invalid order: `stop_loss` is the stop-loss LEG of a bracket/oto/oco and needs an "
                "order_class. For a single stop order with no legs, use order_type='stop' with "
                f"stop_price={stop_loss} instead. To attach this stop to an existing position as one "
                "of two exits, use order_class='oco' with order_type='limit' plus BOTH take_profit "
                "and stop_loss (see the 'advanced-orders' skill).")}
        ot = (order_type or "").lower()
        if ot in {"bracket", "oco", "oto", "simple"}:
            oco_note = "; oco requires 'limit'" if ot == "oco" else ""
            return {"status": "rejected", "reason": (
                f"invalid order: '{ot}' is an order_CLASS value, not an order_type. Pass "
                f"order_class='{ot}' and give order_type the ENTRY's own type "
                f"(market / limit / stop / stop_limit{oco_note}). See the 'advanced-orders' "
                f"skill (load_skill) for a worked example of each shape.")}
        is_advanced = (order_class.lower() != "simple" or take_profit is not None
                       or stop_loss is not None or order_type.lower() == "trailing_stop")
        if is_advanced:
            reason += (" — complex order shape is easy to get wrong; load the 'advanced-orders' "
                       "skill (load_skill) for the exact order_class / order_type / leg params, "
                       "then retry.")
        return {"status": "rejected", "reason": reason}
    return _submit(ctx, intent)


def place_option_order(
    ctx: BenchContext,
    symbol: str,
    side: str,
    qty: float,
    position_intent: str,
    description: str | None = None,
    order_type: str = "market",
    limit_price: float | None = None,
    stop_price: float | None = None,
    time_in_force: str = "day",
) -> dict:
    """Place a basic single-leg option order. `symbol` is the OCC contract; `qty` is whole
    contracts (multiplier 100, no notional, no fractions)."""
    # Same zero-sentinel normalization as place_equity_order: an exhaustive-argument model fills
    # unwanted numeric fields with 0, and a 0 limit/stop is "not set", not a real price.
    limit_price = limit_price or None
    stop_price = stop_price or None
    try:
        intent = OrderIntent(
            symbol=symbol,
            side=Side(side.lower()),
            qty=qty,
            notional=None,
            order_type=OrderType(order_type.lower()),
            limit_price=limit_price,
            stop_price=stop_price,
            time_in_force=TimeInForce(time_in_force.lower()),
            position_intent=PositionIntent((position_intent or "").strip().lower()),
            description=description,
        )
    except (ValueError, KeyError) as e:
        msg = _clean(e)
        if "PositionIntent" in str(e):
            msg += " — use one of: buy_to_open (open a long), buy_to_close (cover a short), sell_to_open (write/short), sell_to_close (close a long)."
        return {"status": "rejected", "reason": f"invalid option order: {msg}"}
    return _submit(ctx, intent)


def cancel_order(ctx: BenchContext, order_id: str) -> dict:
    try:
        ctx.broker.cancel_order(order_id)
    except Exception as e:
        msg = _clean(e)
        # broker bodies often arrive as JSON-in-string; pull `message` out so the agent
        # reads "order is already in filled state" instead of a quoted JSON blob.
        if msg.startswith("{"):
            import json as _json
            try:
                body = _json.loads(msg)
                if isinstance(body, dict) and body.get("message"):
                    msg = str(body["message"])
            except (ValueError, _json.JSONDecodeError):
                pass
        low = msg.lower()
        # Translate the raw broker / Python exception into a self-explaining rejection: WHAT went
        # wrong AND WHERE a valid id comes from.
        if "uuid" in low or "hexadecimal" in low:
            reason = (f"order_id must be a UUID returned from a place_*_order response or from "
                      f"get_account_status (view=orders or view=all_orders). Got: {order_id!r}")
        elif "filled" in low:
            reason = ("order has already filled and cannot be cancelled. The fill is in your book — "
                      "check get_account_status(view=['positions']).")
        elif "cancel" in low and ("already" in low or "state" in low):
            reason = f"order is no longer cancellable ({msg}). Check current state via get_account_status(view=['all_orders'])."
        elif "not found" in low or "404" in low:
            reason = (f"no order with id {order_id!r}. List your open orders with "
                      f"get_account_status(view=['orders']) and use the `id` field.")
        else:
            reason = f"cancel failed: {msg}"
        return {"status": "rejected", "reason": reason, "order_id": order_id}
    return {"status": "cancelled", "order_id": order_id}


def close_position(ctx: BenchContext, symbol: str, qty: float | None = None,
                   percentage: float | None = None, description: str | None = None) -> dict:
    """Liquidate (part of) a position: `qty` OR `percentage` (1-100), or neither for the whole
    position. The broker computes the offsetting market order. `description` exists for
    signature parity with place_*_order and is IGNORED — the ledger intent records a fixed
    "close_position" rationale."""
    if qty is not None and percentage is not None:
        return {"status": "rejected", "reason": "pass qty OR percentage, not both (omit both to close 100%)"}
    if percentage is not None and not (0 < float(percentage) <= 100):
        return {"status": "rejected", "reason": f"percentage must be in (0, 100]; got {percentage}"}
    if qty is not None and float(qty) <= 0:
        return {"status": "rejected", "reason": f"qty must be > 0; got {qty}"}
    symbol = normalize_symbol(symbol)
    # Read the position before closing to describe the remaining quantity.
    held = None
    try:
        held = next((abs(float(p.qty)) for p in ctx.broker.get_positions()
                     if p.symbol.upper() == symbol), None)
    except Exception:
        held = None
    try:
        order = ctx.broker.close_position(symbol, qty=qty, percentage=percentage)
    except PaperReconciliationError as exc:
        return {"status": "unconfirmed", "reason": str(exc), "symbol": symbol}
    except NotImplementedError:
        return {"status": "rejected", "reason": "this market's broker does not support close_position"}
    except Exception as e:
        return {"status": "rejected", "reason": f"close failed: {_clean(e)}", "symbol": symbol}
    out = order_to_dict(order)
    if order.status is OrderStatus.REJECTED:
        reason = order.raw.get("error", "broker rejected")
        low = reason.lower()
        if "position" in low and ("not" in low or "no " in low or "404" in low):
            reason += " — you have no open position in this symbol; check get_account_status(view=['positions'])."
        out["status"] = "rejected"
        out["reason"] = reason
        return out
    # Record the close submission in the current execution ledger.
    if ctx.execution is not None:
        ctx.execution.placed.append(_close_intent(order, qty))
    closing = abs(float(order.qty or 0.0))
    if held and closing and closing < held - 1e-9:
        out["note"] = (f"submission ack — this is a PARTIAL close: {closing:g} of {held:g} held, "
                       f"leaving ~{held - closing:g} open if it fills. Confirm via "
                       f"get_account_status(view=['positions'] or ['all_orders']).")
    else:
        out["note"] = ("submission ack — this closes the WHOLE position. Confirm the actual fill "
                       "via get_account_status(view=['positions'] or ['all_orders']).")
    return out


def _close_intent(order: Order, qty: float | None) -> OrderIntent:
    """Build an intent for recording a broker close order in the execution ledger.

    Use the broker order's side; settlement supplies its actual filled quantity."""
    symbol = normalize_symbol(order.symbol)
    position_intent = None
    if symbol.startswith("O:"):
        position_intent = (PositionIntent.SELL_TO_CLOSE if order.side is Side.SELL
                           else PositionIntent.BUY_TO_CLOSE)
    return OrderIntent(symbol=symbol, side=order.side, qty=(order.qty or qty or 1.0),
                       position_intent=position_intent,
                       order_type=OrderType.MARKET, time_in_force=TimeInForce.DAY,
                       description="close_position")
