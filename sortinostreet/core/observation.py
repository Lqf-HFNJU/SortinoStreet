"""Build the shared account snapshot at the current decision time.

Reads broker state and clock facts through their core interfaces. Market research
is supplied separately by tools gated on as_of = clock.now()."""
from __future__ import annotations

from zoneinfo import ZoneInfo

from sortinostreet.core.broker import Broker, exposure_block, pl_block
from sortinostreet.core.clock import Clock
from sortinostreet.core.models import Observation, order_size_fields


class ObservationBuilder:
    def __init__(self, broker: Broker, clock: Clock, universe: list[str], currency: str = "USD",
                 market_tz: str = "UTC", execution=None) -> None:
        self._broker = broker
        self._clock = clock
        self._universe = list(universe)
        self._currency = currency
        self._market_tz = market_tz
        self._exec = execution          # WindowExecution | None — supplies cum_cost

    def _working(self):
        """Orders still resting, or None when the broker cannot say.

        None vs []: an empty LIST claims "nothing is working"; None declines to claim anything, and
        the serializer then omits the field rather than asserting a truth it does not have."""
        try:
            working = list(self._broker.get_orders(open_only=True))
        except Exception:
            working = None
        return working

    def build(self, turn: int, notes: str = "") -> Observation:
        """Build a snapshot at clock.now() from broker state and session facts.

        Include working orders and fills since the previous decision when available."""
        account = self._broker.get_account()
        positions = self._broker.get_positions()
        clk = self._clock
        working = self._working()
        # Same computation get_account_status publishes, from the one definition, so the number in
        # the snapshot cannot disagree with the number the tool returns. Broker equity already
        # includes all booked fees in both modes, so nothing here nets cum_cost out again.
        pl = pl_block(self._broker, self._exec, account.equity)
        pl.update(exposure_block(positions, account.equity or 0.0))
        # Read confirmed fills from the shared ledger so rebuilt snapshots retain
        # the previous settlement feedback.
        fills = list(getattr(self._exec, "last_window_fills", None) or []) if self._exec else None
        return Observation(
            as_of=clk.now(),
            turn=turn,
            account=account,
            positions=positions,
            market_open=clk.is_market_open(),
            universe=list(self._universe),
            currency=self._currency,
            market_tz=self._market_tz,
            notes=notes,
            cum_cost=float(getattr(self._exec, "cum_cost", 0.0) or 0.0),
            pl=pl,
            working_orders=working,
            last_window_fills=fills,
            last_fills_error=getattr(self._exec, "last_fills_error", None),
            session_date=clk.session_date(),
            session_index=clk.session_index(),
            sessions_total=clk.run_span_days(),
            mark_kind=clk.mark_kind(),
            is_first_decision_of_session=clk.is_first_decision_of_session(),
            is_last_decision_of_session=clk.is_last_decision_of_session(),
        )


def observation_to_dict(o: Observation, *, extra: dict | None = None) -> dict:
    """Serialize the snapshot shared by all harnesses.

    Present times in the market timezone and balances inclusive of booked fees;
    cum_cost is reporting metadata and must not be subtracted again. Harness-owned
    extra fields are inserted after session to keep prompt formatting stable."""
    acct = o.account
    try:
        local = o.as_of.astimezone(ZoneInfo(o.market_tz))
    except Exception:
        local = o.as_of              # degraded: keep the raw instant rather than crash
    out = {
        "market_time": local.strftime("%a %Y-%m-%d %H:%M %Z"),
        "session": "REGULAR" if o.market_open else "CLOSED",
    }
    if o.session_index and o.sessions_total:
        out["run_day"] = f"{o.session_index} of {o.sessions_total}"
    if extra:
        out.update(extra)
    out.update({
        "currency": o.currency,
        "account": {
            "cash": round(acct.cash, 4),
            "equity": round(acct.equity, 4),
            "buying_power": round(acct.buying_power, 4),
            # The broker has already booked simulated or real fees into these balances.
            # REALIZED P&L beside the balances, matching the unrealized_pl each position carries.
            # Omitted (not zeroed) when the broker keeps no running total or the session has no
            # baseline yet — see core.broker.pl_block.
            **(o.pl or {}),
        },
        # Use the same position fields as tools.context.position_to_dict, including
        # the current mark used to compute market value.
        "positions": [{"symbol": p.symbol, "qty": p.qty, "avg_entry_price": p.avg_entry_price,
                       "market_value": p.market_value, "unrealized_pl": p.unrealized_pl,
                       "current_price": p.current_price}
                      for p in o.positions],
        "notes": o.notes,
    })
    # Include working-order identities, triggers, and cancellation IDs. Omit the
    # field when the broker cannot answer; an empty list confirms no working orders.
    if o.working_orders is not None:
        out["working_orders"] = [_working_order(x) for x in o.working_orders]
    if o.last_fills_error:
        out["fills_since_last_decision_error"] = o.last_fills_error
    if o.last_window_fills is not None and (not o.last_fills_error or o.last_window_fills):
        # Already dicts from the env's fill ledger (symbol/side/filled_qty/filled_avg_price/status,
        # plus the option-expiry events, which carry `side: "exercise"` and an `underlying`). Renamed
        # to the short keys the rest of the snapshot uses, and trimmed of what a decision cannot act
        # on. A partial fill keeps its remainder in `working_orders`, so the two lists read together.
        out["fills_since_last_decision"] = [_fill_line(f) for f in o.last_window_fills
                                            if not f.get("recovered_at")]
        recovered = [_fill_line(f) for f in o.last_window_fills if f.get("recovered_at")]
        if recovered:
            out["recovered_fills"] = recovered
            out["recovered_fills_note"] = (
                "Previously unrecorded executions recovered from broker history. "
                "Their filled_at timestamps are the original execution times; "
                "these are not new orders or fills from the current decision.")
    return out


def _val(x):
    """`.value` for an enum, the thing itself otherwise — a raw `Side.BUY` in a response is a Python
    repr the agent cannot echo back into an order."""
    return getattr(x, "value", x)


def _fill_line(f) -> dict:
    """Serialize a confirmed fill or supplied corporate-action event.

    Preserve event metadata such as ex_date, cash_delta, qty_before, underlying,
    and execution or recovery timestamps when present."""
    g = f.get if isinstance(f, dict) else (lambda k, d=None: getattr(f, k, d))
    d = {"symbol": g("symbol"), "side": _val(g("side")),
         "qty": g("filled_qty"), "price": g("filled_avg_price")}
    if g("underlying"):                       # an option exercise/assignment, not a trade
        d["underlying"] = g("underlying")
    status = _val(g("status"))
    if status and status != "filled":          # e.g. "partially_filled", "exercised", "credited"
        d["status"] = status
    for k in ("ex_date", "cash_delta", "qty_before", "filled_at", "recovered_at"):
        if g(k) is not None:
            d[k] = g(k)
    return d


def _working_order(x) -> dict:
    """One resting order, trimmed to what a decision needs: what it does and what triggers it."""
    d = {"id": x.id, "symbol": x.symbol, "side": _val(x.side), **order_size_fields(x),
         "type": _val(x.order_type), "status": _val(x.status)}
    raw = getattr(x, "raw", None) or {}
    for key, attr in (("limit", "limit_price"), ("stop", "stop_price")):
        v = getattr(x, attr, raw.get(attr))
        if v is not None:
            d[key] = v
    for key in ("trail_percent", "trail_price", "group"):
        if raw.get(key) is not None:
            d[key] = raw[key]
    if x.filled_qty:
        d["filled_qty"] = x.filled_qty        # a PARTIAL fill still resting for the remainder
    tif = raw.get("tif")
    if tif:
        d["time_in_force"] = tif
    return d
