"""SimBroker — local matching broker for backtest (implements the Broker ABC).

Keeps an in-memory ledger (cash + positions + orders). settle() walks every eligible 1-min bar
through the ledger cutoff, matching resting orders independently of the decision cadence.
At the exchange close, settlement includes the last completed regular bar and all close events.
`bar_at` supplies decision-time marks and historical rows for fill-time buying-power valuation; the
latter uses the current bar's open or an older completed bar's close, never a later close.

Fill model (no slippage/impact — by design):
  - market: next-bar OPEN
  - IOC/FOK: one attempt at the next minute's open, with no partial fills or wait for a print
  - dollar orders: determine fractional shares at the matched price, before margin and fees
  - limit: marketable at OPEN -> open; otherwise a range touch -> limit
  - stop: open through the stop -> open; otherwise an intrabar touch -> stop
  - stop_limit: trigger first, then obey the limit; an ambiguous intrabar return to a
                nonmarketable limit waits until the next bar
  - trailing_stop: initialize from the known decision close, match the existing stop,
                   then ratchet after an untriggered bar for the NEXT bar

Advanced classes (same order structure as paper; OHLC matching is an explicit approximation):
  - bracket: entry + take-profit(limit) + stop-loss(stop/stop_limit); children ACTIVATE
             only on entry fill and are OCO to each other.
  - oto:     entry + ONE exit child, activated on entry fill.
  - oco:     two exits on an EXISTING position, OCO-linked from the start.
All symbols settle opening executions before intrabar touches. Within each phase
OCO resolves ambiguous candidates at the less favorable exit price. Linked exits
inherit DAY/GTC and must still reduce a position when they execute.
"""
from __future__ import annotations

import itertools
import logging
import math
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sortinostreet.core.advanced_orders import advanced_order_rejection, needs_advanced_market_price
from sortinostreet.core.broker import Broker
from sortinostreet.core.clock import Clock, settlement_time
from sortinostreet.core.matching import validate_sim_broker_state
from sortinostreet.core.models import (
    Account, Order, OrderClass, OrderIntent, OrderStatus, OrderType, Position,
    PositionIntent, Side, TimeInForce, order_size_fields,
)
from sortinostreet.brokers.sim_costs import SimCostLedger, validate_cost_checkpoint
from sortinostreet.core.position_intent import linked_order_rejection, position_intent_rejection
from sortinostreet.core.session import RTH_CLOSE, RTH_OPEN
from sortinostreet.core.symbols import OCC_SYMBOL, normalize_symbol
from sortinostreet.markets.us_equity_hours import RegularSchedule, equity_trade_date

log = logging.getLogger(__name__)


class _FillValuationError(ValueError):
    """No causally available price for an exposure-increasing execution."""


class _OrderMatchError(ValueError):
    """An order lacks the state needed to match its declared type."""


class _ExpirySettlementError(ValueError):
    """A terminal option event has no causally valid closing price."""


@dataclass(frozen=True)
class _BarMatch:
    """A candidate, before any account movement or OCO cancellation."""
    price: float | None = None
    at_open: bool = False
    newly_triggered: bool = False
    trigger_at_open: bool = False


class SimBroker(Broker):
    simulated = True        # local matching: rollbackable ledger, checkpointable state

    def __init__(self, market_data, *, starting_cash: float = 100_000.0,
                 margin_multiplier: float = 4.0,
                 schedule: RegularSchedule | None = None,
                 session_open_local: str | None = None, session_close_local: str | None = None,
                 cost_model=None) -> None:
        # Costs enter the same cash ledger as fills, so each subsequent execution
        # sees preceding fees in buying power. The environment reads reporting totals.
        # With margin_multiplier=4, buying_power = equity×4 − used margin for buys and
        # shorts. A multiplier of 1 is unlevered, not long-only. This simplified Reg-T
        # model has no maintenance margin, margin calls, or overnight multiplier change.
        self._md = market_data
        self._cash = starting_cash
        self._margin_mult = float(margin_multiplier)
        self._schedule = schedule
        self._zone = ZoneInfo(getattr(market_data, "_market_tz", "America/New_York"))
        self._sess_open = time.fromisoformat(session_open_local) if session_open_local else RTH_OPEN
        self._sess_close = time.fromisoformat(session_close_local) if session_close_local else RTH_CLOSE
        self._pos: dict[str, dict] = {}
        self._orders: list[Order] = []
        self._clock: Clock | None = None
        self._seq = itertools.count(1)
        self._last_ts = None        # end of the previous settle window (1-min walk start)
        self._splits_cache: dict = {}       # symbol -> [(exec_date, ratio)]  (ratio=to/from), lazy
        self._applied_splits: set = set()   # (symbol, exec_date) already applied — idempotent guard
        self._divs_cache: dict = {}         # symbol -> [(ex_date, cash_per_share)], lazy
        self._applied_divs: set = set()     # (symbol, ex_date) already credited — idempotent guard
        self._applied_expiries: set = set() # OCC symbols already settled at expiry — idempotent guard
        # Corporate-action events record cash/share changes without orders. Only option-expiry
        # events reach the agent; dividend and split events remain available for audit because
        # AlpacaBroker does not provide equivalent feedback.
        self._pending_ca_events: list = []
        # Queue fill-time rejections for environment feedback and tracing. Submission has
        # already returned by the time matching checks buying power.
        self._pending_rejects: list = []
        self._realized_pl = 0.0     # cumulative, gross of cost; see _move_position
        self._cost_source = cost_model
        self._cost_ledger = SimCostLedger(cost_model)
        self._in_transaction = False

    def configure_cost_model(self, model) -> None:
        """Bind an environment-supplied cost model before any execution."""
        if model is self._cost_source:
            return
        if self._in_transaction or self._cost_ledger.has_activity:
            raise ValueError("cannot change simulator fee model after an execution")
        self._cost_ledger = SimCostLedger(model)
        self._cost_source = model

    @property
    def cum_cost(self) -> float:
        return self._cost_ledger.cum_cost

    def cost_state(self) -> dict:
        if self._in_transaction:
            raise RuntimeError("cannot checkpoint a simulator transaction in progress")
        return self._cost_ledger.state()

    def validate_checkpoint(self, state: dict) -> None:
        """Read-only resume preflight, before any external clock is restored."""
        if not isinstance(state, dict):
            raise ValueError("simulator checkpoint must be an object")
        validate_sim_broker_state(state.get("broker"))
        validate_cost_checkpoint(state, self._cost_source)

    def fee_events_since(self, index: int = 0) -> list[dict]:
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            raise ValueError("fee event cursor must be a nonnegative integer")
        if index > len(self._cost_ledger.events):
            raise ValueError("fee event cursor exceeds simulator ledger")
        return deepcopy(self._cost_ledger.events[index:])

    def fee_events(self) -> list[dict]:
        return self.fee_events_since(0)

    def _transaction(self, operation):
        """Keep direct settles and signal checkpoints at complete ledger boundaries."""
        if self._in_transaction:
            raise RuntimeError("nested simulator transaction")
        # Providers, clocks and the disclosure model are external references.
        # The environment owns rollback of its advancing clock.
        external = {"_md", "_clock", "_cost_source", "_schedule"}
        before = {key: deepcopy(value) for key, value in self.__dict__.items()
                  if key not in external}
        self._in_transaction = True
        try:
            return operation()
        except BaseException:
            for key in list(self.__dict__):
                if key not in external:
                    del self.__dict__[key]
            self.__dict__.update(before)
            raise
        finally:
            self._in_transaction = False

    def settle_cost_day(self) -> float:
        """Bill the active day once, including an explicit truncated-run close."""
        if self._clock is None:
            raise ValueError("simulator fee settlement requires a bound clock")
        def operation():
            amount = self._cost_ledger.settle_day(self._local(self._now()))
            self._cash -= amount
            return amount
        return self._transaction(operation)

    def _settle_costs_through(self, at: datetime) -> float:
        local = self._local(at)
        day = self._trade_date(local)
        amount = self._cost_ledger.through(local, trade_date=day, close=self._close_at(day))
        self._cash -= amount
        return amount

    def settle_costs_through(self, at: datetime) -> float:
        """Book a reached close/date boundary even when no order matched there."""
        return self._transaction(lambda: self._settle_costs_through(at))

    def get_asset_info(self, symbol: str) -> dict | None:
        """Return universe metadata for pre-trade advisories.

        Shortability is inferred from the instrument type by markets.universe.asset_meta
        and labelled as an inference; it is not a broker borrow-availability check."""
        from sortinostreet.markets.universe import asset_meta
        meta = asset_meta(symbol)
        if meta is None:
            return None
        return {"tradable": True, "shortable": meta["shortable"],
                "shortable_basis": meta["shortable_basis"],
                "kind": meta["kind"], "leverage": meta["leverage"], "direction": meta["direction"]}

    def _now(self):
        """The account cutoff can precede a scheduled review invocation."""
        return settlement_time(self._clock) if self._clock is not None else None

    def _submit_instant(self):
        """Return the end of the final bar visible to this decision.

        The decision grid labels a window by that bar's start. A decision labelled
        11:30 consumes the close of [11:30:00, 11:31:00), so submission is timestamped
        11:30:59 and cannot fill before the next bar opens. Return None when unbound."""
        now = self._now()
        if now is None:
            return None
        return now + self._bar_width() - timedelta(seconds=1)

    def bind_clock(self, clock: Clock) -> None:
        self._clock = clock
        # Seed the matching cursor at the simulation start before the clock advances, so
        # the first settlement includes the first decision window.
        if self._last_ts is None:
            self._last_ts = settlement_time(clock)

    # ── checkpoint / resume ────────────────────────────────────────────────────
    def state(self) -> dict:
        """Full serializable ledger state; restoring it reproduces the broker exactly. The
        corp-action idempotency sets and the settle-window cursor must round-trip too, or a resumed
        run re-applies a split or re-walks a matched window."""
        if self._in_transaction:
            raise RuntimeError("cannot checkpoint a simulator transaction in progress")
        return {
            "cash": self._cash,
            "pos": {s: dict(p) for s, p in self._pos.items()},   # {sym:{qty,avg_entry}} — plain floats
            "orders": [self._order_to_dict(o) for o in self._orders],
            "last_ts": _dt_iso(self._last_ts),
            "applied_splits": [list(k) for k in self._applied_splits],
            "applied_divs": [list(k) for k in self._applied_divs],
            "applied_expiries": sorted(self._applied_expiries),
            "seq": self._seq_peek(),                             # next id counter value
            "realized_pl": self._realized_pl,
            "cost_ledger": self._cost_ledger.state(),
            "pending_ca_events": deepcopy(self._pending_ca_events),
            "pending_rejects": deepcopy(self._pending_rejects),
        }

    def restore(self, state: dict) -> None:
        validate_sim_broker_state(state)
        staged_cost = deepcopy(self._cost_ledger)
        staged_cost.restore(state.get("cost_ledger"))
        executed = {str(order.get("id")) for order in state.get("orders", [])
                    if float(order.get("filled_qty", 0.0)) > 0}
        if executed != staged_cost.processed_fills:
            raise ValueError("fee execution identities do not match saved broker fills")
        self._transaction(lambda: self._restore_ledger(state, staged_cost))

    def _restore_ledger(self, state: dict, staged_cost) -> None:
        self._cash = float(state["cash"])
        self._pos = {s: {"qty": float(p["qty"]), "avg_entry": float(p["avg_entry"])}
                     for s, p in state.get("pos", {}).items()}
        self._orders = [self._order_from_dict(d) for d in state.get("orders", [])]
        self._last_ts = _iso_dt(state.get("last_ts"))
        self._applied_splits = {tuple(k) for k in state.get("applied_splits", [])}
        self._applied_divs = {tuple(k) for k in state.get("applied_divs", [])}
        self._applied_expiries = set(state.get("applied_expiries", []))
        self._seq = itertools.count(int(state.get("seq", 1)))
        self._realized_pl = float(state.get("realized_pl", 0.0))
        self._cost_ledger = staged_cost
        self._pending_ca_events = deepcopy(state.get("pending_ca_events", []))
        self._pending_rejects = deepcopy(state.get("pending_rejects", []))

    def _seq_peek(self) -> int:
        """Next id counter value WITHOUT consuming the counter: the highest existing sim-<n> order
        id + 1. Ids are monotonic, so max+1 never collides."""
        mx = 0
        for o in self._orders:
            if isinstance(o.id, str) and o.id.startswith("sim-"):
                try:
                    mx = max(mx, int(o.id[4:]))
                except ValueError:
                    pass
        return mx + 1

    @staticmethod
    def _order_to_dict(o: Order) -> dict:
        raw = dict(o.raw or {})
        # raw may hold a PositionIntent enum — store its .value; everything else in raw is
        # already JSON-native.
        pi = raw.get("position_intent")
        if pi is not None and hasattr(pi, "value"):
            raw["position_intent"] = pi.value
        return {
            "id": o.id, "symbol": o.symbol, "side": o.side.value, "qty": o.qty,
            "status": o.status.value, "order_type": o.order_type.value,
            "filled_qty": o.filled_qty, "filled_avg_price": o.filled_avg_price,
            "submitted_at": _dt_iso(o.submitted_at), "filled_at": _dt_iso(o.filled_at),
            "updated_at": _dt_iso(o.updated_at),
            "limit_price": o.limit_price, "raw": raw,
        }

    @staticmethod
    def _order_from_dict(d: dict) -> Order:
        raw = dict(d.get("raw") or {})
        status = OrderStatus(d["status"])
        symbol = d["symbol"]
        # Normalize working contracts for pricing while preserving executed symbols.
        if status in (OrderStatus.PENDING, OrderStatus.ACCEPTED):
            symbol = normalize_symbol(symbol)
        pi = raw.get("position_intent")
        if isinstance(pi, str):
            try:
                raw["position_intent"] = PositionIntent(pi)
            except ValueError:
                pass
        return Order(
            id=d["id"], symbol=symbol, side=Side(d["side"]), qty=d["qty"],
            status=status, order_type=OrderType(d["order_type"]),
            filled_qty=d.get("filled_qty", 0.0), filled_avg_price=d.get("filled_avg_price"),
            submitted_at=_iso_dt(d.get("submitted_at")), filled_at=_iso_dt(d.get("filled_at")),
            updated_at=_iso_dt(d.get("updated_at")),
            limit_price=d.get("limit_price"), raw=raw,
        )

    # ── price helpers ────────────────────────────────────────────────────────
    def _bar_width(self) -> timedelta:
        width = getattr(getattr(self._md, "_bars", None), "_bar_minutes", None)
        return timedelta(minutes=width() if callable(width) else 1)

    def _local(self, ts):
        """`ts` in market-local time. A naive timestamp is assumed to already BE local."""
        return ts.astimezone(self._zone) if ts.tzinfo is not None else ts.replace(tzinfo=self._zone)

    def _trade_date(self, ts: datetime) -> date:
        local = self._local(ts)
        return self._schedule.trade_date(local) if self._schedule is not None else local.date()

    def _close_at(self, day: date) -> datetime:
        if self._schedule is not None:
            return self._schedule.close(day)
        return datetime.combine(day, self._sess_close, self._zone)

    def _in_session(self, ts) -> bool:
        """Only bars in a scheduled regular session are eligible for matching."""
        local = self._local(ts)
        if self._schedule is not None:
            session = self._schedule.session(self._trade_date(local))
            return session is not None and session.contains(local)
        return self._sess_open <= local.time() < self._sess_close

    def _bar_cutoff(self, at: datetime) -> datetime:
        """Decision instants label bars. The close labels the end of the last bar."""
        if at == self._close_at(self._trade_date(at)):
            return at - self._bar_width()
        return at

    def _match_bar(self, symbol: str, now: datetime):
        """Bar AT the cursor (falls back to the most recent bar <= it) — the MARK price source,
        used by decision and historical buying-power valuation. Execution matching itself walks
        bars_between(start, now) one 1-min bar at a time."""
        return self._md.bar_at(symbol, now) if hasattr(self._md, "bar_at") else None

    def _split_adjusted_mark(self, symbol: str, price: float, stamp: datetime | None) -> float:
        """Express a stale, unadjusted print in the ledger's current share units.

        An overnight stock print can already belong to the new trade date.
        Apply each later split booked in this ledger once, leaving the raw
        execution bars and option premiums unchanged.
        """
        if not self._applied_splits or symbol.startswith("O:"):
            return price
        if not isinstance(stamp, datetime) or stamp != stamp:
            return price
        printed = equity_trade_date(self._local(stamp)).isoformat()
        pending = {day for sym, day in self._applied_splits if sym == symbol and day > printed}
        if pending:
            for day, ratio in self._splits_for(symbol):
                if day in pending:
                    price /= ratio
                    pending.remove(day)
        return price

    def _mark_px(self, symbol: str, now) -> float | None:
        if now is None:
            return None
        cutoff = self._bar_cutoff(now)
        regular = getattr(self._md, "last_regular_bar", None)
        if cutoff != now and callable(regular):
            bar = regular(symbol, cutoff)
        else:
            bar = self._match_bar(symbol, cutoff)
        if bar is None:
            return None
        stamp = getattr(bar, "timestamp", None)
        if not isinstance(stamp, datetime):
            stamp = getattr(bar, "name", None)
        return self._split_adjusted_mark(symbol, float(bar.close), stamp)

    def _trailing_initial_mark(self, symbol: str, submitted_at: datetime) -> float:
        """The close already visible at submission, never a later execution bar's extreme.

        Unlike fill-time valuation, a decision has consumed its final bar's close. Verify the
        actual row timestamp and its width before accepting that close as the initial anchor.
        """
        now = self._now()
        if now is None or submitted_at is None:
            raise ValueError("trailing stop requires a timestamped decision price")
        try:
            bar = self._match_bar(symbol, now)
        except FileNotFoundError:
            bar = None
        stamp = getattr(bar, "timestamp", None)
        if not isinstance(stamp, datetime):
            stamp = getattr(bar, "name", None)
        if not isinstance(stamp, datetime) or stamp != stamp:
            raise ValueError(f"trailing stop price timestamp unavailable for {symbol}")
        local_stamp = self._local(stamp)
        known_close = local_stamp + self._bar_width() - timedelta(seconds=1)
        if local_stamp > self._local(now) or known_close > self._local(submitted_at):
            raise ValueError(f"trailing stop cannot use a future price for {symbol}")
        return self._positive_order_number(getattr(bar, "close", None), "trailing initial price")

    @staticmethod
    def _positive_order_number(value, name: str) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise _OrderMatchError(f"{name} must be a finite positive number") from exc
        if isinstance(value, bool) or not math.isfinite(number) or number <= 0:
            raise _OrderMatchError(f"{name} must be a finite positive number")
        return number

    @classmethod
    def _trailing_offset(cls, raw: dict, anchor: float) -> float:
        amount, percent = raw.get("trail_price"), raw.get("trail_percent")
        if (amount is None) == (percent is None):
            raise _OrderMatchError("trailing stop requires exactly one trail distance")
        if amount is not None:
            return cls._positive_order_number(amount, "trail_price")
        return anchor * cls._positive_order_number(percent, "trail_percent") / 100.0

    def _fill_mark(self, symbol: str, ts: datetime, current_bars: dict,
                   cache: dict[str, float]) -> float:
        """A bar-start valuation snapshot, independent of the later decision-time clock.

        A bar that has opened but not finished contributes its OPEN. A completed older bar
        contributes its CLOSE. This same snapshot prices holdings and option underlyings for
        all fills in the bar; cash/quantities are still recomputed after every execution.
        Untimestamped fallback rows cannot establish when a price became available.
        """
        if symbol in cache:
            return cache[symbol]
        bar = current_bars.get(symbol)
        if bar is not None:
            # bars_between supplies the authoritative timestamp even for a row without metadata.
            stamp = ts
        else:
            try:
                bar = self._match_bar(symbol, ts)
            except FileNotFoundError:
                bar = None
            if bar is None:
                raise _FillValuationError(f"no historical price for {symbol} at {ts.isoformat()}")
            stamp = getattr(bar, "timestamp", None)
            if not isinstance(stamp, datetime):
                stamp = getattr(bar, "name", None)  # pandas Series retains its actual row index
        # pandas.NaT is a datetime subclass but represents no known instant.
        if not isinstance(stamp, datetime) or stamp != stamp:
            raise _FillValuationError(f"price timestamp unavailable for {symbol}")
        local_ts, local_stamp = self._local(ts), self._local(stamp)
        if local_stamp > local_ts:
            raise _FillValuationError(f"future price timestamp for {symbol}")
        field = "close" if local_stamp + self._bar_width() <= local_ts else "open"
        value = getattr(bar, field, None)
        try:
            price = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise _FillValuationError(f"{field} price unavailable for {symbol}") from exc
        if (isinstance(value, bool) or not math.isfinite(price) or price < 0
                or (price == 0 and not symbol.startswith("O:"))):
            raise _FillValuationError(f"invalid {field} price for {symbol}")
        if field == "close":
            price = self._split_adjusted_mark(symbol, price, stamp)
        cache[symbol] = price
        return price

    def _position_px(self, symbol: str, position: dict, now, mark=None) -> float:
        if mark is not None:
            return mark(symbol)
        price = self._mark_px(symbol, now)
        # An option premium may have fallen all the way to zero.
        if price is None or (price == 0 and not symbol.startswith("O:")):
            return position["avg_entry"]
        return price

    @staticmethod
    def _mult(symbol: str) -> int:
        """Contract multiplier: OCC option symbols (O:...) are priced per-share but 1 contract
        controls 100 shares, so premium/cash/market_value scale by 100; equities are 1. Alpaca
        bakes this into fills and position values — omit it and option P&L and buying power are
        off by 100×."""
        return 100 if symbol.startswith("O:") else 1

    # ── truth reads ──────────────────────────────────────────────────────────
    def _position_values(self, now, *, mark=None, positions=None) -> dict[str, float]:
        """Signed market value per held symbol (short = negative), incl. ×100 for options."""
        positions = self._pos if positions is None else positions
        return {s: p["qty"] * self._position_px(s, p, now, mark) * self._mult(s)
                for s, p in positions.items() if abs(p["qty"]) > 1e-9}

    @staticmethod
    def _regt_naked_req(otype: str, strike: float, spot: float | None, premium: float) -> float:
        """Reg-T naked (uncovered) option margin requirement, PER CONTRACT, already ×100.
        The standard broker formula: premium + max(20%×underlying − out-of-the-money amount,
        10%×[underlying for calls / strike for puts]). When the underlying spot can't be
        marked (no bar), fall back to a conservative 20%×strike + premium."""
        prem = max(premium, 0.0) * 100.0
        if spot is None or spot <= 0:
            return 0.20 * strike * 100.0 + prem
        if otype == "call":
            otm = max(0.0, strike - spot)                      # call OTM when strike > spot
            base = max(0.20 * spot - otm, 0.10 * spot)
        else:                                                  # put OTM when strike < spot
            otm = max(0.0, spot - strike)
            base = max(0.20 * spot - otm, 0.10 * strike)
        return base * 100.0 + prem

    def _option_margin_req(self, occ: str, qty: float, px: float, now, *, mark=None) -> float:
        """Margin (equity dollars) a single option position/order consumes, BEFORE the caller's
        ×mult scaling. Long → 100% of premium (non-marginable, no loan value); short → full Reg-T
        naked requirement. `qty` is signed contracts, `px` the per-share premium."""
        n = abs(qty)
        if qty > 0:                                            # long: pay 100% premium
            return px * n * 100.0
        parsed = self._parse_occ(occ)                          # short: Reg-T naked
        if parsed is None:
            return px * n * 100.0
        underlying, otype, strike, _ = parsed
        spot = mark(underlying) if mark is not None else self._mark_px(underlying, now)
        return self._regt_naked_req(otype, strike, spot, px) * n

    def _option_used_margin(self, now, *, mark=None, positions=None) -> float:
        """Option collateral in equity dollars. Process shorts in OCC symbol order.

        Use share cover first, then the nearest eligible strike(s), breaking ties by
        symbol. This deterministic allocation consumes each hedge at most once.
        Long premiums are always fully funded. Unpaired shorts pay naked margin.
        """
        positions = self._pos if positions is None else positions
        opts = {s: dict(positions[s]) for s in sorted(positions)
                if s.startswith("O:") and abs(positions[s]["qty"]) > 1e-9}
        used = 0.0
        by_und: dict[str, list] = {}          # underlying -> legs, for pairing
        for occ, p in opts.items():
            parsed = self._parse_occ(occ)
            if parsed is None:
                used += self._option_margin_req(occ, p["qty"],
                                                self._position_px(occ, p, now, mark), now, mark=mark)
                continue
            und, otype, strike, expiry = parsed
            by_und.setdefault(und, []).append((occ, p, otype, strike, expiry))
        for und, legs in by_und.items():
            spot_shares = positions.get(und, {}).get("qty", 0.0)   # long shares available to cover
            covered_budget = max(spot_shares, 0.0)
            longs = [(occ, p, ot, k, e) for (occ, p, ot, k, e) in legs if p["qty"] > 0]
            shorts = [(occ, p, ot, k, e) for (occ, p, ot, k, e) in legs if p["qty"] < 0]
            # long legs: 100% premium always
            for occ, p, ot, k, e in longs:
                px = self._position_px(occ, p, now, mark)
                used += px * abs(p["qty"]) * 100.0
            for occ, p, ot, k, e in shorts:
                n = abs(p["qty"])
                px = self._position_px(occ, p, now, mark)
                remaining = n
                # 1) covered call: short calls covered by long shares (100 shares per contract)
                if ot == "call" and covered_budget >= 100.0:
                    cov = min(remaining, covered_budget // 100.0)
                    remaining -= cov
                    covered_budget -= cov * 100.0
                    # covered portion: 0 option margin (stock secures it)
                if remaining <= 1e-9:
                    continue
                naked = self._option_margin_req(occ, -1, px, now, mark=mark)
                # A short position can be hedged across several strikes. Leave
                # uneconomic pairs available for the other short positions.
                hedges = sorted((abs(k - h_k) * 100.0, h_occ, h_p)
                                for h_occ, h_p, h_type, h_k, h_exp in longs
                                if h_type == ot and h_exp == e and h_p["qty"] > 1e-9)
                for width, _, hedge in hedges:
                    if remaining <= 1e-9 or width >= naked:
                        break
                    paired = min(remaining, hedge["qty"])
                    used += width * paired
                    remaining -= paired
                    hedge["qty"] -= paired
                used += naked * remaining
        return used

    def _equity_and_bp(self, now, *, mark=None, positions=None, cash=None) -> tuple[float, float]:
        """(equity, buying_power). equity = cash + Σ signed position value (shorts subtract);
        buying_power = equity × margin_multiplier − used_margin. `used` is |market value| for stocks
        (so the 4× multiplier applies) but the Reg-T requirement × margin_multiplier for options, so
        the ×mult in `bp` cancels and options are charged at 1× equity dollars — long options are
        non-marginable and short options never get 4×."""
        vals = self._position_values(now, mark=mark, positions=positions)
        used = self._margin_mult * self._option_used_margin(now, mark=mark, positions=positions)
        used += math.fsum(abs(v) for s, v in vals.items() if not s.startswith("O:"))
        equity = (self._cash if cash is None else cash) + math.fsum(vals.values())
        bp = equity * self._margin_mult - used
        return equity, bp

    def get_account(self) -> Account:
        now = self._now()
        equity, bp = self._equity_and_bp(now)
        # Sub-cent fees are part of the authoritative ledger. Round only in
        # display serializers; rounding here silently removes them from scoring.
        return Account(cash=self._cash, equity=equity,
                       buying_power=max(bp, 0.0), currency="USD",
                       as_of=now or datetime.now().astimezone(), raw={})

    def get_positions(self) -> list[Position]:
        now = self._now()
        out = []
        for sym, p in self._pos.items():
            if abs(p["qty"]) < 1e-9:
                continue
            px = self._position_px(sym, p, now)
            m = self._mult(sym)
            out.append(Position(symbol=sym, qty=p["qty"], avg_entry_price=p["avg_entry"],
                                market_value=round(p["qty"] * px * m, 2),
                                unrealized_pl=round((px - p["avg_entry"]) * p["qty"] * m, 2),
                                current_price=px, raw={}))
        return out

    def get_orders(self, *, open_only: bool = False, limit: int | None = None) -> list[Order]:
        out = self._orders
        if open_only:
            out = [o for o in out if o.status in (OrderStatus.PENDING, OrderStatus.ACCEPTED)]
        if limit is not None:
            # _orders is in submission order; newest first to match Alpaca's listing
            return list(reversed(out[-limit:])) if limit > 0 else []
        return list(out)

    # ── submit ────────────────────────────────────────────────────────────────
    def _require_trading_window(self) -> None:
        """Enforce the replay schedule even for callers outside the harness."""
        if self._schedule is None:
            return
        clock = self._clock
        if clock is None or not self._in_session(clock.now()) or not clock.is_market_open():
            raise ValueError("Backtest order changes require a regular trading window.")

    def submit_order(self, intent: OrderIntent) -> Order:
        self._require_trading_window()
        if intent.extended_hours:
            raise ValueError("Backtests support regular-session trading only. "
                             "Omit extended_hours or set it to false.")
        # Direct broker callers can also supply a bare OCC contract. Normalize it
        # before price lookup so cash, margin, positions and fees use the same units.
        symbol = normalize_symbol(intent.symbol)
        if intent.position_intent is not None and not OCC_SYMBOL.fullmatch(symbol):
            raise ValueError("option position_intent requires an OCC contract symbol")
        if symbol.startswith("O:") and intent.qty is None:
            raise ValueError("option orders require contract quantity instead of notional")
        if symbol != intent.symbol:
            intent = replace(intent, symbol=symbol)
        now = self._now()
        submitted_at = self._submit_instant()
        if submitted_at is None and intent.time_in_force in (TimeInForce.IOC, TimeInForce.FOK):
            raise ValueError("immediate orders require a bound simulation clock")
        cls = intent.order_class or OrderClass.SIMPLE
        qty = intent.qty
        if intent.notional is not None and not math.isfinite(intent.notional):
            raise ValueError("notional must be finite")
        if cls is not OrderClass.SIMPLE:
            reference = None
            if needs_advanced_market_price(intent):
                try:
                    reference = self._mark_px(symbol, now)
                except (FileNotFoundError, KeyError):
                    pass
            reason = advanced_order_rejection(intent, reference)
            if reason:
                raise ValueError(reason)
            held = self._pos.get(symbol, {}).get("qty", 0.0)
            working = self.get_orders(open_only=True) if cls is OrderClass.OCO else []
            reason = linked_order_rejection(intent, held, working)
            if reason:
                raise ValueError(reason)
        if cls is OrderClass.OCO:
            # two exits on an existing position, no entry — both active, OCO-linked.
            gid = f"oco-{next(self._seq)}"
            self._new_order(intent.symbol, intent.side, qty, OrderType.LIMIT, submitted_at,
                            limit_price=intent.take_profit_limit, group=gid, active=True,
                            tif=intent.time_in_force, notional=intent.notional, reduce_only=True,
                            position_intent=intent.position_intent)
            stop_type = OrderType.STOP_LIMIT if intent.stop_loss_limit is not None else OrderType.STOP
            entry = self._new_order(intent.symbol, intent.side, qty, stop_type, submitted_at,
                                    stop_price=intent.stop_loss_stop,
                                    limit_price=intent.stop_loss_limit, group=gid, active=True,
                                    tif=intent.time_in_force, notional=intent.notional, reduce_only=True,
                                    position_intent=intent.position_intent)
            return entry

        # entry order (simple / bracket / oto / trailing)
        entry = self._new_order(intent.symbol, intent.side, qty, intent.order_type, submitted_at,
                                limit_price=intent.limit_price, stop_price=intent.stop_price,
                                trail_price=intent.trail_price, trail_percent=intent.trail_percent,
                                position_intent=intent.position_intent, active=True,
                                tif=intent.time_in_force, notional=intent.notional)
        if cls in (OrderClass.BRACKET, OrderClass.OTO):
            # stash exit specs on the entry; children are created when the entry fills.
            exit_side = Side.SELL if intent.side is Side.BUY else Side.BUY
            entry.raw["children"] = {
                "exit_side": exit_side.value, "qty": qty,
                "take_profit_limit": intent.take_profit_limit,
                "stop_loss_stop": intent.stop_loss_stop,
                "stop_loss_limit": intent.stop_loss_limit,
                "bracket": cls is OrderClass.BRACKET,
            }
        return entry

    def _new_order(self, symbol, side, qty, otype, submitted_at, *, limit_price=None, stop_price=None,
                   trail_price=None, trail_percent=None, group=None, active=True,
                   position_intent=None, tif=None, notional=None,
                   reduce_only=False) -> Order:
        raw = {"stop_price": stop_price, "active": active}
        if notional is not None:
            raw["notional"] = float(notional)
        if reduce_only:
            raw["reduce_only"] = True
        if group:
            raw["group"] = group
        if position_intent is not None:
            raw["position_intent"] = position_intent
        raw["tif"] = (tif.value if hasattr(tif, "value") else tif) or "day"
        if otype is OrderType.TRAILING_STOP or trail_price is not None or trail_percent is not None:
            otype = OrderType.TRAILING_STOP
            raw["trail_price"] = trail_price
            raw["trail_percent"] = trail_percent
            anchor = self._trailing_initial_mark(symbol, submitted_at)
            offset = self._trailing_offset(raw, anchor)
            initial_stop = anchor - offset if side is Side.SELL else anchor + offset
            raw["hwm"] = anchor
            raw["stop_price"] = self._positive_order_number(initial_stop, "initial trailing stop")
        o = Order(id=f"sim-{next(self._seq)}", symbol=symbol, side=side, qty=float(qty or 0.0),
                  status=OrderStatus.ACCEPTED, order_type=otype, filled_qty=0.0,
                  submitted_at=submitted_at, limit_price=limit_price, raw=raw)
        self._orders.append(o)
        return o

    def cancel_order(self, order_id: str) -> None:
        """Cancel a working order; raise for an unknown or terminal order.

        This follows Alpaca's distinction between unknown IDs and orders that can no
        longer be cancelled."""
        self._require_trading_window()
        for i, o in enumerate(self._orders):
            if o.id != order_id:
                continue
            if o.status in (OrderStatus.PENDING, OrderStatus.ACCEPTED):
                self._orders[i] = _with(o, status=OrderStatus.CANCELLED,
                                        updated_at=self._submit_instant())
                return
            raise ValueError(f"order {order_id} is already in {o.status.value} state and cannot "
                             f"be cancelled")
        raise ValueError(f"no order with id {order_id!r} — ids come from a place_*_order response "
                         f"or get_account_status(view='orders')")

    def close_position(self, symbol: str, *, qty=None, percentage=None) -> Order:
        symbol = normalize_symbol(symbol)
        held = self._pos.get(symbol, {}).get("qty", 0.0)
        if abs(held) < 1e-9:
            raise ValueError(f"no open position in {symbol}")
        q = abs(held) if qty is None and percentage is None else (
            qty if qty is not None else abs(held) * percentage / 100.0)
        # A close may reduce the position only to flat. Reject quantities above the
        # available position, following Alpaca close-position semantics.
        if q > abs(held) + 1e-9:
            raise ValueError(f"cannot close {q:g} of {symbol}: only {abs(held):g} held. Closing "
                             f"cannot cross zero — omit qty to flatten, or place an explicit "
                             f"opposite-side order if you mean to reverse the position.")
        # options close in whole contracts: a percentage landing on a fraction (50% of 3) floors
        # to whole contracts so the close is a legal order — a fractional contract can't exist.
        if symbol.startswith("O:"):
            import math
            q = float(math.floor(q + 1e-9))
            if q < 1:
                raise ValueError(f"{symbol}: {percentage}% of {abs(held):g} contract(s) rounds to 0 "
                                 f"whole contracts — nothing to close")
        side = Side.SELL if held > 0 else Side.BUY
        closing_intent = (PositionIntent.SELL_TO_CLOSE if held > 0
                          else PositionIntent.BUY_TO_CLOSE)
        intent = OrderIntent(symbol=symbol, side=side, qty=q, order_type=OrderType.MARKET,
                             position_intent=closing_intent)
        reason = position_intent_rejection(intent, held, self.get_orders(open_only=True))
        if reason:
            raise ValueError(reason)
        if not symbol.startswith("O:"):
            intent = OrderIntent(symbol=symbol, side=side, qty=q, order_type=OrderType.MARKET)
        order = self.submit_order(intent)
        order.raw["reduce_only"] = True
        return order

    # ── corporate actions (splits) ─────────────────────────────────────────────
    def _splits_for(self, symbol: str) -> list[tuple]:
        """[(execution_date_str, ratio)] for symbol, ratio = split_to/split_from (>1 forward,
        <1 reverse). Lazy-loaded from the store's corp_actions and cached; empty if the symbol
        has none or there is no store."""
        if symbol in self._splits_cache:
            return self._splits_cache[symbol]
        out: list[tuple] = []
        store = getattr(self._md, "store", None)
        if store is not None:
            try:
                df = store.read_df(store.corp_actions(symbol, "splits"))
            except Exception:
                df = None
            if df is not None and not df.empty:
                for r in df.itertuples():
                    sf, st = float(r.split_from), float(r.split_to)
                    if sf > 0 and st > 0:
                        out.append((str(r.execution_date)[:10], st / sf))
        self._splits_cache[symbol] = out
        return out

    def _apply_splits(self, start, now) -> None:
        """Apply any split whose execution_date falls in the market-local trading days of
        (start, now] to HELD positions AND resting orders, like a real broker on the split date.
        Forward split (ratio>1, e.g. 1→8 ⇒ ratio=8): qty×8, avg_entry÷8, resting limit/stop
        prices÷8, order qty×8, so market value and trigger levels stay continuous across the
        ex-split bars; reverse (ratio<1) is the same math. Idempotent via _applied_splits."""
        s_day, n_day = self._trade_date(start), self._trade_date(now)
        # Symbols with exposure: held positions + open orders, plus the UNDERLYINGS of any
        # held/ordered option — an option carries no split record of its own, so a split on the
        # underlying is only found by looking the underlying up.
        exposed = set(self._pos) | {o.symbol for o in self._orders
                                    if o.status in (OrderStatus.PENDING, OrderStatus.ACCEPTED)}
        underlyings = {p[0] for s in exposed if (p := self._parse_occ(s)) is not None}
        for sym in sorted(exposed | underlyings):
            is_option = sym.startswith("O:")
            for exec_date, ratio in self._splits_for(sym):
                if (sym, exec_date) in self._applied_splits:
                    continue
                d = date.fromisoformat(exec_date)
                # half-open on start so the window that FIRST advances past the split boundary
                # owns the adjustment (and only that window).
                if not (s_day < d <= n_day):
                    continue
                self._applied_splits.add((sym, exec_date))
                # Do not apply stock split arithmetic to an option contract. Adjusted strikes
                # and deliverables require adjusted-contract data; keep the option unchanged
                # and emit the corporate-action warning.
                self._warn_option_splits(sym, exec_date, ratio)
                if is_option:
                    continue                         # never apply stock split math to an option
                p = self._pos.get(sym)
                if p is not None and abs(p["qty"]) > 1e-12:
                    before = p["qty"]
                    p["qty"] *= ratio
                    p["avg_entry"] /= ratio
                    # RECORD it: share count and cost basis both changed with no order behind them,
                    # so an agent tracking its own position from fills would silently disagree with
                    # the broker from here on.
                    self._pending_ca_events.append({
                        "kind": "split", "symbol": sym, "ex_date": str(exec_date)[:10],
                        "event_id": f"split:{sym}:{str(exec_date)[:10]}",
                        "effective_at": self._local(now).isoformat(),
                        "ratio": ratio, "qty_before": before, "qty_after": p["qty"],
                        "cash_delta": 0.0})
                for i, o in enumerate(self._orders):
                    if o.symbol != sym or o.status not in (OrderStatus.PENDING, OrderStatus.ACCEPTED):
                        continue
                    # A caller may have submitted a new-unit order after the
                    # event but before reconciling. Never rebase that new order.
                    if o.submitted_at is not None and o.submitted_at >= now:
                        continue
                    qty = o.qty * ratio
                    raw = dict(o.raw or {})
                    # Only absolute trail distances change units. Percentages stay fixed.
                    for key in ("stop_price", "hwm", "trail_price"):
                        if raw.get(key) is not None:
                            raw[key] /= ratio
                    # Pending bracket/OTO exits live on the entry until it fills.
                    # Copy their spec so earlier order snapshots retain the old units.
                    if raw.get("children"):
                        children = dict(raw["children"], qty=qty)
                        for key in ("take_profit_limit", "stop_loss_stop", "stop_loss_limit"):
                            if children.get(key) is not None:
                                children[key] /= ratio
                        raw["children"] = children
                    new_limit = o.limit_price / ratio if o.limit_price is not None else None
                    self._orders[i] = _with(o, qty=qty, limit_price=new_limit, raw=raw)

    def _warn_option_splits(self, underlying: str, exec_date: str, ratio: float) -> None:
        """Report options affected by an underlying split without repricing them.

        OCC adjustments can change strikes, deliverables, or contract identifiers.
        Without adjusted-contract prices, leave held options and open orders untouched
        and emit a warning plus one audit event per affected OCC. The caller's
        _applied_splits set makes this idempotent."""
        affected = {s for s in self._pos if (p := self._parse_occ(s)) is not None and p[0] == underlying
                    and abs(self._pos[s]["qty"]) > 1e-12}
        affected |= {o.symbol for o in self._orders
                     if o.status in (OrderStatus.PENDING, OrderStatus.ACCEPTED)
                     and (p := self._parse_occ(o.symbol)) is not None and p[0] == underlying}
        if not affected:
            return
        log.warning(
            "%s split (ratio=%s, ex-date=%s). Missing adjusted-contract data for %s. "
            "Option strikes and expiry settlements may be inaccurate.",
            underlying, ratio, exec_date, sorted(affected))
        for occ in sorted(affected):
            self._pending_ca_events.append({
                "occ": occ, "underlying": underlying, "action": "option_split_unadjusted",
                "settle_px": None, "strike": None, "shares": 0.0, "cash_delta": 0.0,
                "split_ratio": ratio, "ex_date": exec_date})

    # ── corporate actions (dividends) ──────────────────────────────────────────
    def _dividends_for(self, symbol: str) -> list[tuple]:
        """[(ex_date_str, cash_per_share)] for symbol, from the store's corp_actions dividends,
        lazy-loaded + cached. Options (O:...) never pay dividends — skip. Empty if the symbol has
        none or there is no store."""
        if symbol in self._divs_cache:
            return self._divs_cache[symbol]
        by_date: dict[str, list[float]] = {}
        if not symbol.startswith("O:"):
            store = getattr(self._md, "store", None)
            if store is not None:
                try:
                    df = store.read_df(store.corp_actions(symbol, "dividends"))
                except Exception:
                    df = None
                if df is not None and not df.empty and "ex_date" in df.columns:
                    for r in df.itertuples():
                        amt = getattr(r, "cash_amount", None)
                        if amt is not None:
                            by_date.setdefault(str(r.ex_date)[:10], []).append(float(amt))
        # The downloader deduplicates distributions by identity. A regular
        # and a special dividend can share one ex-date and one ledger event.
        out = [(day, math.fsum(amounts)) for day, amounts in sorted(by_date.items())]
        self._divs_cache[symbol] = out
        return out

    def _apply_dividends(self, start, now) -> None:
        """Apply the ex-date cash approximation to boundary-time holdings.

        No dividend receivable or pay-date cash accounting is modeled. Process the
        previous day's trades before this date event and before the date's first bar.
        A long receives cash and a short pays. Apply same-date splits before dividends."""
        s_day, n_day = self._trade_date(start), self._trade_date(now)
        for sym, p in sorted(self._pos.items()):
            if abs(p["qty"]) < 1e-12:
                continue
            for ex_date, cash_ps in self._dividends_for(sym):
                if (sym, ex_date) in self._applied_divs:
                    continue
                d = date.fromisoformat(ex_date)
                if not (s_day < d <= n_day):
                    continue
                self._applied_divs.add((sym, ex_date))
                delta = p["qty"] * cash_ps              # long: +cash; short (qty<0): -cash
                self._cash += delta
                # Record the dividend cash movement as a corporate-action audit event.
                self._pending_ca_events.append({
                    "kind": "dividend", "symbol": sym, "ex_date": str(ex_date)[:10],
                    "event_id": f"dividend:{sym}:{str(ex_date)[:10]}",
                    "effective_at": self._local(now).isoformat(),
                    "cash_per_share": cash_ps, "qty": p["qty"], "cash_delta": round(delta, 4)})

    # ── corporate actions (option expiry: exercise-by-exception) ─────────────────
    @staticmethod
    def _parse_occ(occ: str):
        """OCC option symbol -> (underlying, 'call'|'put', strike, expiry 'YYYY-MM-DD'), None for
        a non-option symbol. Mirrors OfflineOptionData._parse_occ in data/providers/offline.py."""
        if not occ.startswith("O:"):
            return None
        body = occ[2:]
        try:
            strike = int(body[-8:]) / 1000.0
            cp = body[-9]
            ymd = body[-15:-9]
            expiry = f"20{ymd[0:2]}-{ymd[2:4]}-{ymd[4:6]}"
            underlying = body[:-15]
        except (ValueError, IndexError):
            return None
        return underlying, ("call" if cp == "C" else "put"), strike, expiry

    def _apply_option_expiries(self, start, now) -> None:
        """Process the configured regular close before any later market bar.

        Use exercise-by-exception with a 100-share deliverable. The final complete
        underlying RTH bar is mandatory; missing data must not turn a held contract
        into zero value. Working orders expire even without an option position."""
        local_now = self._local(now)
        exposed = set(self._pos) | {o.symbol for o in self._orders
                    if o.status in (OrderStatus.PENDING, OrderStatus.ACCEPTED)}
        for occ in sorted(exposed):
            parsed = self._parse_occ(occ)
            if parsed is None:
                continue
            underlying, otype, strike, expiry = parsed
            exp_close = self._close_at(date.fromisoformat(expiry))
            if exp_close > local_now:
                continue
            qty = self._pos.get(occ, {}).get("qty", 0.0)
            working = [(i, o) for i, o in enumerate(self._orders)
                       if o.symbol == occ and o.status in (OrderStatus.PENDING, OrderStatus.ACCEPTED)
                       and (o.submitted_at is None or o.submitted_at <= now)]
            if not working and abs(qty) < 1e-12:
                continue
            if abs(qty) > 1e-12 and occ in self._applied_expiries:
                raise _ExpirySettlementError(f"expiry settlement price/state invalid for already settled {occ}")
            # Prepare the potentially failing read before changing any order or
            # position. The enclosing settle transaction also covers prior bars.
            S = self._expiry_close_price(underlying, exp_close) if abs(qty) > 1e-12 else None
            for i, order in working:
                # Include inactive children and orders submitted after expiry:
                # they cannot trade, and terminal time must not predate creation.
                ended = max(exp_close, order.submitted_at) if order.submitted_at else exp_close
                self._orders[i] = _with(order, status=OrderStatus.EXPIRED, updated_at=ended,
                                       raw={**(order.raw or {}), "active": False})
                self._pending_ca_events.append({
                    "kind": "expiry_order", "occ": occ, "underlying": underlying,
                    "action": "expiry_order_expired", "order_id": order.id,
                    "event_id": f"expiry_order:{order.id}", "effective_at": ended.isoformat(),
                    "cash_delta": 0.0, "shares": 0.0})
            if abs(qty) < 1e-12:
                continue
            self._applied_expiries.add(occ)
            itm = (S >= strike + 0.01) if otype == "call" else (S <= strike - 0.01)
            # share delivery sign: long call / short put -> receive shares (+);
            # long put / short call -> deliver shares (-).
            # The original premium has already moved cash. Realize it once as the
            # contract expires and keep any share delivery at its strike basis.
            self._move_position(occ, -qty, 0.0, mult=100)
            if not itm:
                self._pending_ca_events.append({
                    "kind": "exercise", "occ": occ, "underlying": underlying, "action": "expire_worthless",
                    "event_id": f"expiry:{occ}", "effective_at": exp_close.isoformat(),
                    "settle_px": S, "strike": strike, "shares": 0.0, "cash_delta": 0.0})
                continue
            if otype == "call":
                signed_shares = abs(qty) * 100 if qty > 0 else -abs(qty) * 100
            else:  # put
                signed_shares = -abs(qty) * 100 if qty > 0 else abs(qty) * 100
            cash_before = self._cash
            self._move_position(underlying, signed_shares, strike, mult=1)
            self._pending_ca_events.append({
                "kind": "exercise", "occ": occ, "underlying": underlying,
                "event_id": f"expiry:{occ}", "effective_at": exp_close.isoformat(),
                "action": "exercise" if qty > 0 else "assignment",
                "settle_px": S, "strike": strike, "shares": signed_shares,
                "cash_delta": round(self._cash - cash_before, 4)})

    def _expiry_close_price(self, underlying: str, exp_close: datetime) -> float:
        """The timestamped bar ending at this RTH close, never its next minute."""
        try:
            row = self._match_bar(underlying, self._bar_cutoff(exp_close))
        except FileNotFoundError:
            row = None
        stamp = getattr(row, "timestamp", None)
        if not isinstance(stamp, datetime):
            stamp = getattr(row, "name", None)
        if row is None or not isinstance(stamp, datetime) or stamp != stamp:
            raise _ExpirySettlementError(f"expiry settlement price missing timestamp/bar for {underlying}")
        local = self._local(stamp)
        if (local.date() != exp_close.date() or not self._in_session(local)
                or local + self._bar_width() != exp_close):
            raise _ExpirySettlementError(
                f"expiry settlement price for {underlying} must cover the complete RTH close {exp_close.isoformat()}")
        value = getattr(row, "close", None)
        try:
            price = float(value)
        except (ValueError, TypeError, OverflowError) as exc:
            raise _ExpirySettlementError(f"expiry settlement price invalid for {underlying}") from exc
        if isinstance(value, bool) or not math.isfinite(price) or price <= 0:
            raise _ExpirySettlementError(f"expiry settlement price invalid for {underlying}")
        return price

    def drain_rejects(self) -> list:
        """Pop fill-time rejections for the env layer to surface into info['rejects'] -> the trace.
        Empties the buffer."""
        r = self._pending_rejects
        self._pending_rejects = []
        return r

    def drain_ca_events(self) -> list:
        """Pop accumulated corporate-action events (expiry / dividend / split) for the env layer.
        Empties the buffer."""
        ev = self._pending_ca_events
        self._pending_ca_events = []
        return ev

    # ── matching ──────────────────────────────────────────────────────────────
    def settle(self, clock: Clock) -> None:
        """Walk every 1-min bar in (last decision, now] and match open orders against each. A market
        order fills at the OPEN of the first 1-min bar AFTER submission — never on the bar the agent
        was already inside when it decided."""
        return self._transaction(lambda: self._settle(clock))

    def _settle(self, clock: Clock) -> None:
        self._clock = clock
        now = settlement_time(clock)
        start = self._last_ts if self._last_ts is not None else now
        if now < start:
            raise ValueError("simulator settlement clock cannot move backwards")
        # Match through the final completed regular minute. Calendar events
        # below still run through the actual close, even with no closing print.
        bar_end = self._bar_cutoff(now)
        working = self.get_orders(open_only=True)
        syms = {o.symbol for o in working} if start < bar_end else set()
        per_sym = {}
        ticks: set = set()
        # The next minute is a matching event even on a sparse tape. A missing
        # print cannot extend an IOC/FOK order to the next decision or trade.
        for order in working:
            at = self._immediate_at(order)
            if at is not None and start < at <= now:
                ticks.add(at)
        for s in syms:
            # a symbol with no bars in the store must not abort the whole window's matching
            try:
                rows = self._md.bars_between(s, start, bar_end) if hasattr(self._md, "bars_between") else []
            except FileNotFoundError:
                rows = []
            per_sym[s] = {ts: row for ts, row in rows if self._in_session(ts)}
            ticks.update(per_sym[s].keys())
        # Date changes and close events exist even with no working order/bar.
        # Never apply the end date's corporate actions before earlier bars.
        day = self._trade_date(start)
        last_day = self._trade_date(now)
        while day <= last_day:
            rollover = (self._schedule.rollover(day) if self._schedule is not None
                        else datetime.combine(day, time.min, self._zone))
            for event_at in (rollover, self._close_at(day)):
                if start < event_at <= now:
                    ticks.add(event_at)
            day += timedelta(days=1)
        # Initial normalization and a repeat cutoff must still catch overdue
        # positions/orders. The empty (start, now] bar slice prevents re-matching.
        ticks.add(now)
        previous = start
        for ts in sorted(ticks):
            # At a date boundary holdings now include every preceding fill. At
            # the close, the final RTH bar has already completed; expiry delivery
            # must precede the first later bar's orders and buying-power checks.
            if self._trade_date(previous) != self._trade_date(ts):
                self._apply_splits(previous, ts)
                self._apply_dividends(previous, ts)
            self._apply_option_expiries(previous, ts)
            # Prior-day fees change cash before the new day's first BP check.
            self._settle_costs_through(ts)
            previous = ts
            current_bars = {symbol: bars[ts] for symbol, bars in per_sym.items() if ts in bars}
            mark_cache: dict[str, float] = {}
            def mark(symbol):
                return self._fill_mark(symbol, ts, current_bars, mark_cache)
            self._settle_bar(ts, current_bars, mark)
        self._settle_costs_through(now)
        self._last_ts = now

    @staticmethod
    def _immediate_at(order: Order) -> datetime | None:
        """An order submitted at 09:30:59 gets exactly the 09:31:00 opening."""
        if order.raw.get("tif") not in ("ioc", "fok"):
            return None
        if order.submitted_at is None:
            raise ValueError("immediate orders require a submission timestamp")
        return order.submitted_at.replace(second=0, microsecond=0) + timedelta(minutes=1)

    def _expire_order(self, index: int, ts: datetime) -> None:
        order = self._orders[index]
        self._orders[index] = _with(order, status=OrderStatus.EXPIRED, updated_at=ts,
                                    raw={**order.raw, "active": False})

    def _reject_fill(self, index: int, ts: datetime, reason: str) -> None:
        order = self._orders[index]
        raw = {**(order.raw or {}), "error": reason, "active": False}
        self._orders[index] = _with(order, status=OrderStatus.REJECTED, raw=raw, updated_at=ts)
        self._pending_rejects.append({
            "symbol": order.symbol, "reason": reason, "order_id": order.id,
            "side": order.side.value, **order_size_fields(order), "at": "fill",
            "order_type": order.order_type.value})

    def _settle_bar(self, ts: datetime, bars: dict, mark) -> None:
        """Match the start-of-bar book once, then commit all opens before range touches."""
        openings, touches = [], []
        opening_triggers, intrabar_triggers = [], []
        trailing = []
        first_leg = {}
        for i, order in enumerate(self._orders):
            raw = order.raw
            if order.status not in (OrderStatus.PENDING, OrderStatus.ACCEPTED):
                continue
            if order.submitted_at is not None and ts <= order.submitted_at:
                continue
            bar = bars.get(order.symbol) if raw.get("active", True) else None
            immediate_at = self._immediate_at(order)
            if immediate_at is not None:
                if ts < immediate_at:
                    continue
                if ts > immediate_at or bar is None:
                    self._expire_order(i, immediate_at)
                    continue
            elif self._day_expired_at(order, ts):
                self._expire_order(i, ts)
                continue
            if bar is None:
                continue
            try:
                result = self._match(order, bar, opening_only=immediate_at is not None)
            except _OrderMatchError as exc:
                self._reject_fill(i, ts, str(exc))
                continue
            if immediate_at is not None and result.price is None:
                self._expire_order(i, ts)
                continue
            if result.newly_triggered:
                triggers = opening_triggers if result.trigger_at_open else intrabar_triggers
                triggers.append(i)
            if result.price is None:
                if order.order_type is OrderType.TRAILING_STOP:
                    trailing.append(i)
                continue
            # Preserve submission order across unrelated orders. For tied OCO
            # legs, try the less favorable exit first (low sell or high buy).
            group = raw.get("group")
            priority = first_leg.setdefault(group, i) if group else i
            adverse = result.price if order.side is Side.SELL else -result.price
            candidates = openings if result.at_open else touches
            candidates.append((priority, adverse, i, result.price))

        sequence = 0
        for triggers, candidates in ((opening_triggers, openings), (intrabar_triggers, touches)):
            # A gap can trigger a stop-limit at the open without filling it.
            # A sibling cancelled at the open cannot trigger later in the bar.
            for i in triggers:
                order = self._orders[i]
                if order.status in (OrderStatus.PENDING, OrderStatus.ACCEPTED):
                    self._orders[i] = _with(order, updated_at=ts, raw={**order.raw, "stop_triggered": True})
            for _, _, i, price in sorted(candidates):
                # Re-read the order and account after every earlier fill. OCO
                # cancellation requires a fill, so rejection leaves its sibling eligible.
                order = self._orders[i]
                if order.status not in (OrderStatus.PENDING, OrderStatus.ACCEPTED):
                    continue
                if self._execute_candidate(i, order, price, ts, mark, sequence):
                    sequence += 1

        for i in trailing:
            order = self._orders[i]
            if order.status in (OrderStatus.PENDING, OrderStatus.ACCEPTED):
                self._update_trail(order, bars[order.symbol])

    def _execute_candidate(self, index: int, order: Order, price: float, ts: datetime,
                           mark, sequence: int) -> bool:
        """Size a candidate at execution and commit cash, fees and linked orders together."""
        raw = order.raw
        if raw.get("notional") is not None:
            if not math.isfinite(price) or price <= 0:
                self._reject_fill(index, ts, "a dollar order needs a finite positive fill price")
                return False
            qty = raw["notional"] / price
            if not math.isfinite(qty) or qty <= 1e-9:
                self._reject_fill(index, ts, "invalid share quantity at the matched price")
                return False
            order = _with(order, qty=qty)
        if raw.get("children"):
            # An entry crossing zero protects only the newly opened shares.
            held = self._pos.get(order.symbol, {}).get("qty", 0.0)
            closing = max(0.0, held if order.side is Side.SELL else -held)
            opened = order.qty - closing
            if opened <= 1e-9:
                self._reject_fill(index, ts, "bracket or OTO would only reduce an existing position")
                return False
            raw = {**raw, "children": {**raw["children"], "qty": opened}}
        # A dollar OCO could not reserve an exact quantity at submission.
        # Honor earlier working exits without counting its own sibling.
        prior = []
        if raw.get("group") and raw.get("notional") is not None:
            prior = [o for o in self._orders[:index] if o.raw.get("group") != raw["group"]]
        allowed, reason = self._can_fill(order, price, ts, mark=mark, prior=prior)
        if not allowed:
            self._reject_fill(index, ts, reason)
            return False
        filled = _with(order, status=OrderStatus.FILLED, filled_qty=order.qty,
                       filled_avg_price=price, filled_at=ts, updated_at=ts,
                       raw={**raw, "fill_sequence": sequence})
        self._orders[index] = filled
        self._apply_fill(filled, price)
        self._cash -= self._cost_ledger.on_fill(_intent_of(filled), filled, self._local(ts),
                                                trade_date=self._trade_date(ts))
        self._on_fill(filled, ts)
        return True

    def _day_expired_at(self, o: Order, ts) -> bool:
        """Return whether a day order has reached its submission session's close.

        The expiry boundary is the configured market close, independently of date rollover."""
        raw = o.raw or {}
        if raw.get("tif", "day") != "day" or o.submitted_at is None:
            return False
        close = self._close_at(self._trade_date(o.submitted_at))
        return self._local(ts) >= close

    def _may_remove_cover(self, symbol: str, held: float, remaining: float) -> bool:
        """Could reducing this position remove share cover or a vertical hedge?"""
        if held < 0:
            return False
        leg = self._parse_occ(symbol)
        short_calls = 0.0
        for occ, position in self._pos.items():
            if position["qty"] >= 0:
                continue
            short = self._parse_occ(occ)
            if short is None:
                continue
            underlying, kind, _, expiry = short
            if leg is not None and (leg[0], leg[1], leg[3]) == (underlying, kind, expiry):
                return True
            if underlying == symbol and kind == "call":
                short_calls -= position["qty"]
        return max(0.0, remaining) // 100 < min(short_calls, held // 100)

    def _can_fill(self, o: Order, fill_px: float, fill_ts: datetime, *, mark, prior=()) -> tuple[bool, str]:
        """Check inventory and project buying power without changing the ledger.

        The traded instrument is valued at its execution price. Other positions
        and option underlyings use the causal snapshot for the matching bar.
        """
        held = self._pos.get(o.symbol, {}).get("qty", 0.0)
        raw = o.raw or {}
        pi = raw.get("position_intent")
        if (raw.get("reduce_only") or raw.get("group")) and pi is None:
            pi = (PositionIntent.BUY_TO_CLOSE if o.side is Side.BUY
                  else PositionIntent.SELL_TO_CLOSE)
        if pi is not None:
            intent = OrderIntent(symbol=o.symbol, side=o.side, qty=o.qty,
                                 position_intent=pi)
            reason = position_intent_rejection(intent, held, prior)
            if reason:
                return False, reason
        signed = o.qty if o.side is Side.BUY else -o.qty
        remaining = held + signed
        reducing = held * signed < 0 and abs(signed) <= abs(held) + 1e-9
        # A close which cannot release collateral needs no unrelated market
        # data. This also lets a short option be bought back with no spot mark.
        if reducing and not self._may_remove_cover(o.symbol, held, remaining):
            return True, ""

        def execution_mark(symbol):
            return fill_px if symbol == o.symbol else mark(symbol)

        positions = self._pos.copy()
        if abs(remaining) < 1e-9:
            positions.pop(o.symbol, None)
        else:
            positions[o.symbol] = {"qty": remaining, "avg_entry": fill_px}
        cash = self._cash - signed * fill_px * self._mult(o.symbol)
        try:
            _, after = self._equity_and_bp(fill_ts, mark=execution_mark,
                                           positions=positions, cash=cash)
            if after >= -1e-6:
                return True, ""
            _, before = self._equity_and_bp(fill_ts, mark=execution_mark)
        except _FillValuationError as exc:
            return False, f"buying power unavailable at fill time: {exc}"
        # An existing deficit may be worked down, including by a reduction
        # that frees more stock margin than the uncovered options consume.
        if reducing and after >= before - 1e-6:
            return True, ""
        return False, (f"insufficient buying power to {o.side.value} {o.qty} {o.symbol}: "
                       f"projected portfolio shortfall ${-after:,.2f}")

    @staticmethod
    def _limit_match(side: Side, limit: float, bar, opening_only: bool) -> _BarMatch:
        opening = float(bar.open)
        if (side is Side.BUY and opening <= limit) or (side is Side.SELL and opening >= limit):
            return _BarMatch(opening, at_open=True)
        if opening_only:
            return _BarMatch()
        if (side is Side.BUY and bar.low <= limit) or (side is Side.SELL and bar.high >= limit):
            return _BarMatch(limit)
        return _BarMatch()

    @staticmethod
    def _stop_match(side: Side, stop: float, bar, opening_only: bool) -> _BarMatch:
        opening = float(bar.open)
        if (side is Side.BUY and opening >= stop) or (side is Side.SELL and opening <= stop):
            return _BarMatch(opening, at_open=True)
        if opening_only:
            return _BarMatch()
        if (side is Side.BUY and bar.high >= stop) or (side is Side.SELL and bar.low <= stop):
            return _BarMatch(stop)
        return _BarMatch()

    def _match(self, o: Order, bar, *, opening_only: bool) -> _BarMatch:
        """Evaluate one bar without changing the order, account, or OCO siblings.

        Intrabar touches use the no-slippage threshold convention. A newly triggered
        stop-limit can fill at that threshold if its limit permits; otherwise a return
        to its limit has unknown ordering and is deferred. Open-triggered limits are
        active before the remaining range and may fill later in the same bar.
        IOC/FOK can use only the open, including for the stop and limit tests."""
        raw = o.raw or {}
        if o.order_type is OrderType.MARKET:
            return _BarMatch(float(bar.open), at_open=True)
        if o.order_type is OrderType.LIMIT:
            limit = self._positive_order_number(o.limit_price, "limit_price")
            return self._limit_match(o.side, limit, bar, opening_only)
        if o.order_type is OrderType.STOP_LIMIT:
            stop = self._positive_order_number(raw.get("stop_price"), "stop_price")
            limit = self._positive_order_number(o.limit_price, "limit_price")
            if raw.get("stop_triggered"):
                return self._limit_match(o.side, limit, bar, opening_only)
            trigger = self._stop_match(o.side, stop, bar, opening_only)
            if trigger.price is None:
                return _BarMatch()
            if trigger.at_open:
                match = self._limit_match(o.side, limit, bar, opening_only)
                return _BarMatch(match.price, at_open=match.at_open, newly_triggered=True,
                                 trigger_at_open=True)
            permitted = (stop <= limit if o.side is Side.BUY else stop >= limit)
            return _BarMatch(stop if permitted else None, newly_triggered=True)
        if o.order_type in (OrderType.STOP, OrderType.TRAILING_STOP):
            stop = self._positive_order_number(raw.get("stop_price"), "stop_price")
            if o.order_type is OrderType.TRAILING_STOP:
                anchor = self._positive_order_number(raw.get("hwm"), "trailing watermark")
                self._trailing_offset(raw, anchor)
            return self._stop_match(o.side, stop, bar, opening_only)
        raise _OrderMatchError(f"unsupported order type: {o.order_type!r}")

    def _update_trail(self, o: Order, bar) -> None:
        """After an untriggered bar, ratchet the existing stop for the NEXT bar only."""
        raw = o.raw
        # sell-trail (protect a long): track the HIGH, stop = high - offset, only rises.
        if o.side is Side.SELL:
            hwm = max(raw["hwm"], float(bar.high))
            raw["hwm"] = hwm
            off = self._trailing_offset(raw, hwm)
            new_stop = hwm - off
            raw["stop_price"] = max(raw["stop_price"], new_stop)
        else:  # buy-trail (protect a short): track the LOW, stop = low + offset, only falls.
            lwm = min(raw["hwm"], float(bar.low))
            raw["hwm"] = lwm
            off = self._trailing_offset(raw, lwm)
            new_stop = lwm + off
            raw["stop_price"] = min(raw["stop_price"], new_stop)

    def _on_fill(self, filled: Order, fill_ts=None) -> None:
        children = (filled.raw or {}).get("children")
        actual_fill = fill_ts if fill_ts is not None else filled.filled_at
        if children and actual_fill is None:
            raise ValueError("child activation requires the entry's actual fill time")
        grp = (filled.raw or {}).get("group")
        if grp:   # OCO sibling: cancel the others in the group
            for i, o in enumerate(self._orders):
                if o.id != filled.id and (o.raw or {}).get("group") == grp \
                        and o.status in (OrderStatus.PENDING, OrderStatus.ACCEPTED):
                    self._orders[i] = _with(o, status=OrderStatus.CANCELLED,
                                            updated_at=fill_ts or filled.filled_at)
        if children:   # bracket/oto entry filled -> activate the exit legs
            # A child's submitted_at is the bar the ENTRY filled at (fill_ts), NOT the entry's
            # decision time: the settle walk's `ts <= submitted_at` guard then lets a child fill
            # only on bars strictly after the entry filled — no intra-bar entry+exit.
            now = actual_fill
            es = Side(children["exit_side"])
            gid = f"grp-{filled.id}"
            # option exit legs must stay routed as options in the cost model: derive the closing
            # intent from the entry's open intent.
            ci = None
            if (filled.raw or {}).get("position_intent") is not None:
                ci = (PositionIntent.SELL_TO_CLOSE if es is Side.SELL
                      else PositionIntent.BUY_TO_CLOSE)
            if children.get("take_profit_limit") is not None:
                self._new_order(filled.symbol, es, children["qty"], OrderType.LIMIT, now,
                                limit_price=children["take_profit_limit"],
                                group=gid if children["bracket"] else None, active=True,
                                position_intent=ci, tif=filled.raw.get("tif"), reduce_only=True)
            if children.get("stop_loss_stop") is not None:
                stop_limit = children.get("stop_loss_limit")
                stop_type = OrderType.STOP_LIMIT if stop_limit is not None else OrderType.STOP
                self._new_order(filled.symbol, es, children["qty"], stop_type, now,
                                stop_price=children["stop_loss_stop"],
                                limit_price=stop_limit,
                                group=gid if children["bracket"] else None, active=True,
                                position_intent=ci, tif=filled.raw.get("tif"), reduce_only=True)

    def _apply_fill(self, o: Order, px: float) -> None:
        signed = o.qty if o.side is Side.BUY else -o.qty
        # Apply notional first (premium × 100 for options); the same enclosing
        # fill transaction then books its fee before the next order can match.
        self._move_position(o.symbol, signed, px, self._mult(o.symbol))

    def _move_position(self, symbol: str, signed_qty: float, px: float, mult: int) -> None:
        """Apply a signed quantity change to a position at price `px`, moving cash by the notional
        (signed_qty × px × mult) and re-averaging entry on same-side adds. A flip through zero
        (sell 150 while long 100) re-bases avg_entry to `px` for the remaining opposite-side qty.
        Pops the position when it nets to flat. Shared by order fills and option-expiry delivery
        (which delivers shares at the strike with mult=1 and no commission)."""
        p = self._pos.setdefault(symbol, {"qty": 0.0, "avg_entry": px})
        # Accrue realized P&L on the quantity that offsets the existing position. A fill
        # that crosses zero realizes only the closing portion; its remainder opens
        # the opposite side.
        if p["qty"] and (p["qty"] > 0) != (signed_qty > 0):
            closing = min(abs(signed_qty), abs(p["qty"]))
            direction = 1.0 if p["qty"] > 0 else -1.0      # long closes on a sell, short on a buy
            self._realized_pl += (px - p["avg_entry"]) * closing * direction * mult
        if p["qty"] == 0 or (p["qty"] > 0) == (signed_qty > 0):
            tot = abs(p["qty"]) + abs(signed_qty)
            p["avg_entry"] = (p["avg_entry"] * abs(p["qty"]) + px * abs(signed_qty)) / tot if tot else px
        elif abs(signed_qty) > abs(p["qty"]):
            p["avg_entry"] = px            # flipped through zero -> new side entry is the fill px
        p["qty"] += signed_qty
        self._cash -= signed_qty * px * mult
        if abs(p["qty"]) < 1e-9:
            self._pos.pop(symbol, None)

    def realized_pl(self) -> float:
        """Trading realized P&L excludes fees; account cash/equity already include them."""
        return round(self._realized_pl, 4)


def _with(o: Order, **kw) -> Order:
    return replace(o, **kw)


def _intent_of(o: Order) -> OrderIntent:
    """Reconstruct the OrderIntent for a filled Order's cost attribution.

    Preserve position_intent so the market fee schedule prices option premiums
    per contract."""
    # This is attribution data, never a resubmitted order. A trailing/advanced
    # order's validation parameters are irrelevant to fee arithmetic and must
    # not be reconstructed into an invalid executable intent.
    return OrderIntent(symbol=o.symbol, side=o.side, qty=o.filled_qty or o.qty,
                       order_type=OrderType.MARKET,
                       position_intent=(o.raw or {}).get("position_intent"))


def _dt_iso(dt):
    return dt.isoformat() if isinstance(dt, datetime) else None


def _iso_dt(s):
    if isinstance(s, str):
        try:
            return datetime.fromisoformat(s)
        except ValueError:
            return None
    return None
