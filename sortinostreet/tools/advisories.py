"""Order advisories describing submission-time consequences and uncertainties.

Accepted orders may queue outside market hours, exceed available holdings, or
fail a later buying-power check. Attach advisories to order-placement responses
so these conditions are visible at submission. Distinguish broker-enforced
constraints from inferred metadata: simulated shortability is advisory because
the simulator has no borrow desk."""
from __future__ import annotations

from sortinostreet.core.models import OrderIntent, OrderType, Side
from sortinostreet.core.position_intent import reserved_reducing_qty
from sortinostreet.tools.context import BenchContext


def order_advisories(ctx: BenchContext, intent: OrderIntent) -> list[str]:
    adv: list[str] = []
    is_option = intent.position_intent is not None
    try:
        market_open = ctx.clock.is_market_open()
    except Exception:
        market_open = True

    # ── execution-timing advisories (market closed) ──────────────────────────
    if not market_open and ctx.mode == "paper":
        if is_option:
            adv.append("Market CLOSED: options do not trade in extended hours — this order is "
                       "queued and will only fill at the next regular open; it will NOT fill now.")
        elif intent.order_type is OrderType.MARKET:
            adv.append("Market CLOSED: market orders do not execute in extended hours — queued for "
                       "the next regular open; it will NOT fill now. To trade pre/post-market use a "
                       "limit order with extended_hours=true.")
        elif intent.order_type is OrderType.LIMIT and intent.extended_hours:
            adv.append("Market CLOSED: eligible for extended-hours execution (limit + extended_hours) "
                       "if it crosses the spread; otherwise it rests until it fills.")
        else:
            adv.append("Market CLOSED: queued for the next regular open; it will NOT fill now. Set "
                       "extended_hours=true on a limit order to allow pre/post-market fills.")

    # extended_hours affects equity limit orders only. A market order waits for
    # the regular session regardless of the flag.
    if (not is_option and intent.order_type is OrderType.MARKET and intent.extended_hours
            and market_open):
        adv.append("extended_hours=true has NO EFFECT on a market order — market orders only "
                   "execute in the regular session. For pre/post-market fills, use a limit order "
                   "with extended_hours=true.")

    # ── affordability (both sides, both instruments) ──────────────────────────
    adv += _affordability_advisory(ctx, intent)

    # ── eligibility advisories (shortability of equity sells) ────────────────
    if not is_option and intent.side is Side.SELL:
        info = _asset_info(ctx, intent.symbol)
        if info is not None and info.get("shortable") is False:
            # Shortability comes from asset metadata. In simulation it is inferred, and
            # this advisory does not reject the short: the simulator has no borrow desk.
            basis = info.get("shortable_basis") or "leveraged/inverse ETFs are usually not borrowable"
            adv.append(f"{intent.symbol} is likely NOT shortable — {basis}. If this sell exceeds "
                       f"your long position the remainder becomes a SHORT, which a live broker "
                       f"would probably reject for lack of borrow even though this simulator fills "
                       f"it. Prefer an inverse ETF for downside exposure here.")
        if info is not None and info.get("tradable") is False:
            adv.append(f"{intent.symbol} is not currently tradable on this broker — the order will be rejected.")
        adv += _oversell_advisory(ctx, intent)

    return adv


def _affordability_advisory(ctx: BenchContext, intent: OrderIntent) -> list[str]:
    """Warn at submission when order notional exceeds buying power.

    The broker enforces affordability at fill time using the execution price.
    This advisory does not replace that check. The adjacent estimated_cost field
    estimates fees only and does not establish affordability."""
    try:
        acct = ctx.broker.get_account()
        bp = float(acct.buying_power)
    except Exception:
        return []
    qty = float(intent.qty or 0.0)
    notional = float(intent.notional or 0.0)
    if not notional and qty:
        px = intent.limit_price
        if px is None:
            try:
                if intent.position_intent is not None:
                    if ctx.option_data is None:
                        return []
                    px = ctx.option_data.get_option_quote(intent.symbol, as_of=ctx.clock.now()).last
                else:
                    px = ctx.market_data.get_quote(intent.symbol, as_of=ctx.clock.now()).last
            except Exception:
                return []
        mult = 100 if (intent.position_intent is not None or intent.symbol.startswith("O:")) else 1
        notional = qty * float(px or 0.0) * mult
    if notional <= 0 or notional <= bp:
        return []
    return [f"This order is worth about ${notional:,.0f} against ${bp:,.0f} of buying power. "
            "The margin required depends on the execution price and the resulting portfolio. "
            "Check get_account_status(view=['all_orders']) for the outcome."]


def _oversell_advisory(ctx: BenchContext, intent: OrderIntent) -> list[str]:
    """Warn when this sell plus resting sell quantities exceeds a long position.

    Their combined fills may cross zero and open a short. Report an advisory rather
    than reject the order, since the resulting short may be intentional."""
    try:
        held = next((float(p.qty) for p in ctx.broker.get_positions()
                     if p.symbol.upper() == (intent.symbol or "").upper()), 0.0)
        resting = [o for o in ctx.broker.get_orders(open_only=True)
                   if o.symbol.upper() == (intent.symbol or "").upper() and o.side is Side.SELL]
    except Exception:
        return []                       # a broker that cannot answer must not block the order
    if held <= 0:                       # already flat or short — the agent is knowingly shorting
        return []
    if any((o.raw or {}).get("notional") and not o.qty for o in resting):
        return [f"A working sell in {intent.symbol} is sized in dollars. Its share count depends "
                "on the execution price. Check your open orders before selling more."]
    resting_qty = reserved_reducing_qty(resting, intent.symbol, Side.SELL)
    this_qty = float(intent.qty or 0.0)  # a notional-sized order has no qty yet; skip it
    if this_qty <= 0 or resting_qty + this_qty <= held + 1e-9:
        return []
    total = resting_qty + this_qty
    ids = ", ".join(o.id for o in resting) or "(none)"
    return [f"OVERSELL: you hold {held:g} {intent.symbol} and already have {resting_qty:g} resting "
            f"in sell orders ({ids}). Adding {this_qty:g} brings total sells to {total:g} — if they "
            f"all fill, {total - held:g} becomes a SHORT position, not a trim. Cancel or resize the "
            f"resting order(s) first if that is not what you intend."]


def _asset_info(ctx: BenchContext, symbol: str) -> dict | None:
    get = getattr(ctx.broker, "get_asset_info", None)
    if get is None:
        return None
    try:
        return get(symbol)
    except Exception:
        return None
