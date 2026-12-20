"""Simulator-owned transaction costs; market models still own the fee arithmetic.

The broker applies each returned amount to cash in the same transaction as this
ledger's state. A daily model retains the complete active day's accrual after a
bill: later fills on that date pay only the increase in the day's rounded bill.
Neither the environment nor a paper broker owns another copy of these balances.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
import math


def _amount(value, source: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{source} must be a finite nonnegative amount")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{source} must be a finite nonnegative amount") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{source} must be a finite nonnegative amount")
    return number


def _numeric_tree(value):
    """The built-in daily accrual is a numeric mapping, never executable code."""
    if not isinstance(value, dict):
        raise ValueError("cost accrual must be an object")
    return {str(key): _amount(number, f"cost accrual {key}") for key, number in value.items()}


def validate_cost_checkpoint(state: dict, model) -> None:
    """Read-only cost preflight, before a recorder truncates or rewrites any run.

    The caller supplies the currently configured local model, so switching fees
    off or changing the schedule cannot relabel an existing fee-inclusive cash
    ledger. Account valuation against the local market tape is checked after
    runtime restoration, also before the recorder resumes writing.
    """
    if not isinstance(state, dict):
        raise ValueError("fee checkpoint must be an object")
    broker, env = state.get("broker"), state.get("env")
    if not isinstance(broker, dict) or not isinstance(env, dict):
        raise ValueError("fee checkpoint requires broker and environment states")
    ledger = SimCostLedger(model)
    ledger.restore(broker.get("cost_ledger"))
    orders = broker.get("orders")
    if not isinstance(orders, list):
        raise ValueError("fee checkpoint requires saved broker orders")
    executed, identities = set(), set()
    for order in orders:
        if not isinstance(order, dict):
            raise ValueError("saved broker order must be an object")
        identity = order.get("id")
        if not isinstance(identity, str) or not identity or identity in identities:
            raise ValueError("saved broker orders require unique identities")
        identities.add(identity)
        if _amount(order.get("filled_qty", 0.0), "saved filled quantity"):
            executed.add(identity)
    if executed != ledger.processed_fills:
        raise ValueError("fee execution identities do not match saved broker fills")
    for key in ("cash",):
        value = broker.get(key)
        if (isinstance(value, bool) or not isinstance(value, (float, int))
                or not math.isfinite(value)):
            raise ValueError(f"checkpoint broker {key} must be finite")
    cost = _amount(env.get("cum_cost"), "checkpoint environment fee total")
    if not math.isclose(cost, ledger.cum_cost, rel_tol=0, abs_tol=1e-9):
        raise ValueError("environment cumulative fees disagree with broker ledger")
    cursor = env.get("fee_event_cursor")
    if type(cursor) is not int or cursor != len(ledger.events):
        raise ValueError("fee checkpoint cursor disagrees with booked events")
    scored_cost = _amount(env.get("scored_cost"), "checkpoint last-scored fee total")
    if not math.isclose(scored_cost, cost, rel_tol=0, abs_tol=1e-9):
        raise ValueError("checkpoint contains fees not yet included in a scored boundary")
    for field in ("pending_fills", "pending_rejects", "pending_fee_events", "pending_corporate_actions"):
        if env.get(field) != []:
            raise ValueError(f"checkpoint contains uncommitted reconciliation events: {field}")
    def timestamp(value, field):
        if not isinstance(value, str):
            raise ValueError(f"checkpoint {field} must be a timezone-aware timestamp")
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"checkpoint {field} must be a timezone-aware timestamp") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError(f"checkpoint {field} must be a timezone-aware timestamp")
        return parsed
    reconciled_at = timestamp(env.get("reconciled_at"), "reconciled_at")
    if reconciled_at != timestamp(broker.get("last_ts"), "broker.last_ts"):
        raise ValueError("checkpoint reconciliation cutoff disagrees with broker settlement")
    turn = state.get("turn")
    if (type(turn) is not int or turn < 0 or type(env.get("turn")) is not int
            or env.get("turn") != turn):
        raise ValueError("fee checkpoint environment turn disagrees with the completed turn")
    previous = env.get("prev_equity")
    if (isinstance(previous, bool) or not isinstance(previous, (float, int))
            or not math.isfinite(previous)):
        raise ValueError("checkpoint previous net equity must be finite")
    terminal = state.get("terminal")
    if terminal is not None:
        if timestamp(env.get("terminal_at"), "terminal_at") != reconciled_at:
            raise ValueError("terminal cutoff disagrees with the last reconciliation")
        if not isinstance(terminal, dict) or ledger.day_settled is not True:
            raise ValueError("terminal checkpoint must have a fully settled fee day")
        total = _amount(terminal.get("cum_cost"), "terminal fee total")
        if not math.isclose(total, ledger.cum_cost, rel_tol=0, abs_tol=1e-9):
            raise ValueError("terminal cumulative fees disagree with broker ledger")
    elif env.get("terminal_at") is not None:
        raise ValueError("nonterminal checkpoint cannot carry a frozen terminal cutoff")


class SimCostLedger:
    def __init__(self, model=None):
        # The disclosure/preview model supplied by runtime must not be mutated by
        # an uncommitted fill or by a fee calculation that subsequently fails.
        self.model = deepcopy(model)
        self.identity = (None if model is None else
                         f"{type(model).__module__}.{type(model).__qualname__}")
        schedule = getattr(model, "fee_schedule", None)
        self.schedule = deepcopy(schedule() if callable(schedule) else
                                 (model.describe() if model is not None else None))
        self.cum_cost = 0.0
        self.active_day: str | None = None
        self.billed_day_cost = 0.0
        self.day_settled = True
        self.processed_fills: set[str] = set()
        self.events: list[dict] = []

    @property
    def has_activity(self) -> bool:
        return bool(self.processed_fills or self.active_day or self.cum_cost)

    @property
    def daily(self) -> bool:
        return callable(getattr(self.model, "day_accrual", None))

    def _post(self, amount, *, kind, day, at, order_id=None) -> float:
        amount = _amount(amount, f"{kind} fee")
        if not amount:
            return 0.0
        event = {"id": f"fee-{len(self.events) + 1}", "kind": kind,
                 "amount": amount, "day": day, "at": at.isoformat()}
        if order_id is not None:
            event["order_id"] = order_id
        self.events.append(event)
        self.cum_cost = math.fsum((self.cum_cost, amount))
        return amount

    def settle_day(self, at: datetime) -> float:
        """Bill the active day's as-yet unpaid amount, without losing its accrual."""
        if self.model is None or self.active_day is None or self.day_settled:
            return 0.0
        staged = deepcopy(self.model)
        target = _amount(staged.settle_day(), "daily fee")
        if target + 1e-9 < self.billed_day_cost:
            raise ValueError("daily fee moved backwards after a prior settlement")
        delta = max(0.0, target - self.billed_day_cost)
        amount = self._post(delta, kind="day", day=self.active_day, at=at)
        self.billed_day_cost = target
        self.day_settled = True
        return amount

    def through(self, local: datetime, *, trade_date: date, close: datetime) -> float:
        """Book fees on the session supplied by the broker's trading calendar."""
        if self.active_day is None:
            return 0.0
        day = trade_date.isoformat()
        if day < self.active_day:
            raise ValueError("fee settlement time precedes the active fee day")
        if day > self.active_day or local >= close:
            return self.settle_day(local)
        return 0.0

    def on_fill(self, intent, fill, local: datetime, *, trade_date: date) -> float:
        """Accrue one simulator execution; return the amount to deduct now."""
        identity = str(fill.id or "")
        if not identity or not fill.filled_qty or fill.filled_at is None:
            raise ValueError("fee attribution requires a complete simulator fill")
        if identity in self.processed_fills:
            return 0.0
        if self.model is None:
            self.processed_fills.add(identity)
            return 0.0
        day = trade_date.isoformat()
        amount = 0.0
        if self.active_day is not None and day < self.active_day:
            raise ValueError("fill date precedes the active fee day")
        if self.active_day is not None and day > self.active_day:
            amount += self.settle_day(local)
            # Clear the completed day only on the private model. The preserved
            # ledger and its cash debit are committed by the enclosing broker.
            staged = deepcopy(self.model)
            _amount(staged.settle_day(), "daily fee")
            self.model = staged
            self.active_day = None
        if self.active_day is None:
            self.active_day = day
            self.billed_day_cost = 0.0
        staged = deepcopy(self.model)
        fee = _amount(staged.charge(intent, fill), "fill fee")
        self.model = staged
        amount += self._post(fee, kind="fill", day=day, at=local, order_id=identity)
        self.processed_fills.add(identity)
        self.day_settled = not self.daily
        return amount

    def state(self) -> dict:
        accrual = getattr(self.model, "day_accrual", None)
        return {"model": self.identity,
                "schedule": deepcopy(self.schedule), "cum_cost": self.cum_cost,
                "active_day": self.active_day, "billed_day_cost": self.billed_day_cost,
                "day_settled": self.day_settled,
                "processed_fills": sorted(self.processed_fills),
                "day_accrual": deepcopy(accrual()) if callable(accrual) else {},
                "events": deepcopy(self.events)}

    def restore(self, state: dict) -> None:
        """Validate the full accounting state before replacing any active field."""
        if not isinstance(state, dict):
            raise ValueError("simulator cost ledger must be an object")
        required = {"model", "schedule", "cum_cost", "active_day",
                    "billed_day_cost", "day_settled", "processed_fills", "day_accrual", "events"}
        if not required <= state.keys():
            raise ValueError("simulator cost ledger is missing required fields")
        if state["model"] != self.identity or state["schedule"] != self.schedule:
            raise ValueError("checkpoint fee model/schedule differs from this simulator")
        total = _amount(state.get("cum_cost"), "cumulative fee")
        billed = _amount(state.get("billed_day_cost"), "billed daily fee")
        day = state.get("active_day")
        if day is not None:
            if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
                raise ValueError("invalid active fee day")
        settled = state.get("day_settled")
        if not isinstance(settled, bool):
            raise ValueError("cost ledger must declare whether its active day is settled")
        fills = state.get("processed_fills")
        if (not isinstance(fills, list) or any(not isinstance(x, str) or not x for x in fills)
                or len(set(fills)) != len(fills)):
            raise ValueError("invalid fee execution identities")
        events = state.get("events")
        if not isinstance(events, list):
            raise ValueError("cost ledger events must be a list")
        amounts = []
        for index, event in enumerate(events, 1):
            if (not isinstance(event, dict) or event.get("id") != f"fee-{index}"
                    or event.get("kind") not in ("fill", "day")):
                raise ValueError("invalid fee event identity or kind")
            amounts.append(_amount(event.get("amount"), "fee event"))
            if not amounts[-1]:
                raise ValueError("zero fees must not create cash events")
            if (not isinstance(event.get("day"), str)
                    or date.fromisoformat(event["day"]).isoformat() != event["day"]):
                raise ValueError("invalid fee event date")
            if not isinstance(event.get("at"), str):
                raise ValueError("fee event requires an ISO posting timestamp")
            datetime.fromisoformat(event["at"])
            if event["kind"] == "fill" and event.get("order_id") not in fills:
                raise ValueError("fee event does not identify an accounted execution")
        if not math.isclose(math.fsum(amounts), total, rel_tol=0, abs_tol=1e-8):
            raise ValueError("fee events do not reconcile to cumulative fees")
        accrual = _numeric_tree(state.get("day_accrual"))
        staged = deepcopy(self.model)
        expected_accrual = getattr(staged, "day_accrual", None)
        expected_keys = set(expected_accrual()) if callable(expected_accrual) else set()
        if set(accrual) != expected_keys:
            raise ValueError("daily fee accrual fields do not match the active model")
        if "fills" in accrual and not accrual["fills"].is_integer():
            raise ValueError("daily accrued fill count must be an integer")
        restore = getattr(staged, "restore_accrual", None)
        if callable(restore):
            restore(accrual)
        elif accrual:
            raise ValueError("stateless fee model cannot restore a daily accrual")
        if day is None and (billed or not settled or accrual and any(accrual.values())):
            raise ValueError("fee accrual requires an active fee day")
        if self.identity is None and (total or day is not None or events or accrual):
            raise ValueError("disabled cost model cannot restore charged fees")
        day_events = math.fsum(e["amount"] for e in events
                               if e["kind"] == "day" and e["day"] == day)
        if not math.isclose(day_events, billed, rel_tol=0, abs_tol=1e-8):
            raise ValueError("daily fee events do not reconcile to the billed day")
        if callable(expected_accrual) and day is not None:
            target = _amount(deepcopy(staged).settle_day(), "restored daily fee")
            if (billed > target + 1e-8 or settled and
                    not math.isclose(billed, target, rel_tol=0, abs_tol=1e-8)):
                raise ValueError("settled daily fee does not reconcile to its accrual")
        self.model = staged
        self.cum_cost = total
        self.active_day = day
        self.billed_day_cost = billed
        self.day_settled = settled
        self.processed_fills = set(fills)
        self.events = deepcopy(events)
