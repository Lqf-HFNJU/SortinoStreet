"""Shared paper/backtest environment: advance, collect fills, and measure broker net equity.

SimBroker owns simulated fee accrual and cash debits. Paper uses the broker's own
balances. The environment mirrors cumulative simulated fees for reporting only;
confirmed execution discovery is independent of whether fees are enabled.
"""
from __future__ import annotations

import logging
import math
from copy import deepcopy
from datetime import datetime
import json

from sortinostreet.core.broker import Broker
from sortinostreet.core.clock import Clock, settlement_time
from sortinostreet.core.cost import CostModel
from sortinostreet.core.environment import TradingEnvironment
from sortinostreet.core.models import Observation, OrderIntent, WindowExecution
from sortinostreet.core.observation import ObservationBuilder
from sortinostreet.env.fills import FillTracker, simulated_fill_key

log = logging.getLogger(__name__)


class LiveEnvironment(TradingEnvironment):
    def __init__(
        self,
        broker: Broker,
        clock: Clock,
        obs_builder: ObservationBuilder,
        execution: WindowExecution,
        *,
        cost_model: CostModel | None = None,
        notes: str = "",
    ) -> None:
        self._broker = broker
        self._clock = clock
        self._obs = obs_builder
        self._exec = execution           # shared with the BenchContext (tools write, we read/reset)
        if cost_model is not None:
            configure = getattr(broker, "configure_cost_model", None)
            if not callable(configure):
                raise ValueError("simulated fees require a broker-owned cost ledger")
            configure(cost_model)
        self._notes = notes
        self._turn = 0
        self._prev_equity = 0.0
        self._cum_cost = 0.0
        self._scored_cost = 0.0
        self._fee_event_cursor = 0
        self._in_step = False
        self._fill_tracker = FillTracker(clock.now())
        self._paper_fill_journal = None
        self._startup_fills_pending = False
        self._process_fill_start = clock.now()
        self._pending_fills: list[dict] = []
        self._pending_rejects: list[dict] = []
        self._pending_fee_events: list[dict] = []
        self._pending_corporate_actions: list[dict] = []
        self._pending_history_fills: list[dict] = []
        self._observed_fill_ids: set[str] = set()
        self._initial_history: dict = {}
        self._reconciled_at: datetime | None = None
        self._terminal_at: datetime | None = None
        self._terminal_result: dict | None = None

    def bind_paper_fill_journal(self, journal) -> None:
        """Share durable execution recovery with the recorder, without owning account balances."""
        self._paper_fill_journal = journal

    def recover_startup_fills(self, recorder, *, require_complete: bool = False) -> None:
        """Project older executions without mislabelling fills made during this process."""
        if self._paper_fill_journal is None:
            return
        self._refresh_fill_feedback()
        if self._startup_fills_pending:
            self.reconcile()
            if require_complete and self._startup_fills_pending:
                raise RuntimeError("paper fill history is unavailable; resume again to finish reconciliation")
        if self._pending_history_fills:
            # Clear only after the durable projection succeeds. Its feedback acknowledgement
            # is independent, so a previously consumed fill is not delivered again here.
            recorder.record_recovered_fills(self._pending_history_fills)
            self._pending_history_fills = []
        self._refresh_fill_feedback()

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def broker(self) -> Broker:
        return self._broker

    def reset(self) -> Observation:
        return self._reset(0)

    def resume_paper(self, turn: int, *, session_date: str | None = None,
                     day_start_equity: float | None = None,
                     day_start_realized: float | None = None) -> Observation:
        """Reattach to the live account at its current time and continue window numbering."""
        if getattr(self._broker, "simulated", False) or self._paper_fill_journal is None:
            raise ValueError("paper resume requires a live paper account and its fill journal")
        if type(turn) is not int or turn < 0:
            raise ValueError("paper resume turn must be a nonnegative integer")
        return self._reset(turn, session_date, day_start_equity, day_start_realized)

    def _reset(self, turn: int, session_date: str | None = None,
               day_start_equity: float | None = None,
               day_start_realized: float | None = None) -> Observation:
        self._turn = turn
        self._sync_cost()
        self._scored_cost = self._cum_cost
        self._fee_event_cursor = 0
        self._fill_tracker = FillTracker(self._clock.now())
        self._process_fill_start = self._clock.now()
        self._startup_fills_pending = self._paper_fill_journal is not None
        self._pending_fills = []
        self._pending_rejects = []
        self._pending_fee_events = []
        self._pending_corporate_actions = []
        self._pending_history_fills = []
        self._observed_fill_ids = set()
        self._initial_history = {}
        self._reconciled_at = None
        self._terminal_at = None
        self._terminal_result = None
        self._exec.reset()
        # Resetting a process is not proof that a model consumed its last feedback.
        self._exec.last_window_fills = []
        self._exec.last_fills_error = None
        self._exec.cum_cost = self._cum_cost
        # On a same-session restart, an unknown original baseline stays unknown.
        # A new session obtains its own baseline from the broker during reconciliation.
        self._exec.session_date = session_date
        self._exec.day_start_equity = day_start_equity
        self._exec.day_start_realized = day_start_realized
        self._window_transaction(lambda: self._reconcile(initial=True))
        self._prev_equity = float(self._broker.get_account().equity)
        self._scored_cost = self._cum_cost
        return self._obs.build(turn=turn, notes=self._notes)

    def _sync_cost(self) -> float:
        """A reporting mirror, never a second account or a cost-model owner."""
        self._cum_cost = float(getattr(self._broker, "cum_cost", 0.0))
        self._exec.cum_cost = self._cum_cost
        return self._cum_cost

    def _fee_events(self) -> list[dict]:
        read = getattr(self._broker, "fee_events", None)
        return list(read()) if callable(read) else []

    @staticmethod
    def _event_key(event: dict) -> str:
        identity = event.get("id") or event.get("event_id")
        return str(identity) if identity is not None else json.dumps(event, sort_keys=True, default=str)

    @classmethod
    def _append_unique(cls, target: list[dict], entries) -> list[dict]:
        known = {cls._event_key(event) for event in target}
        added = []
        for event in entries:
            key = cls._event_key(event)
            if key not in known:
                copied = deepcopy(event)
                target.append(copied)
                added.append(copied)
                known.add(key)
        return added

    def _collect_fee_events(self) -> list[dict]:
        self._sync_cost()
        events = self._fee_events()
        if self._fee_event_cursor > len(events):
            raise ValueError("broker fee history moved backwards")
        added = self._append_unique(self._pending_fee_events, events[self._fee_event_cursor:])
        self._fee_event_cursor = len(events)
        return added

    def _clear_pending_accounting(self) -> None:
        self._pending_fills = []
        self._pending_rejects = []
        self._pending_fee_events = []
        self._pending_corporate_actions = []
        self._pending_history_fills = []

    def reconcile(self) -> dict:
        """Settle and collect through now, without advancing time or consuming a scored window."""
        return self._window_transaction(self._reconcile)

    def _reconcile(self, *, initial=False) -> dict:
        at = settlement_time(self._clock)
        simulated = getattr(self._broker, "simulated", False)
        frozen = self._terminal_at is not None
        if frozen and simulated:
            if at != self._terminal_at:
                raise ValueError("cannot reconcile a simulator beyond its settled terminal cutoff")
            return {"fills": [], "rejects": [], "fee_events": [], "corporate_actions": []}

        # The broker owns idempotence, matching policy and the actual fee debit. Do not advance
        # the decision clock: orders placed after this snapshot cannot fill on its known bar.
        self._broker.settle(self._clock)
        rejects = []
        drain = getattr(self._broker, "drain_rejects", None)
        if callable(drain):
            rejects = list(drain())
            if not frozen:
                self._pending_rejects.extend(deepcopy(rejects))

        real_fills = []
        try:
            if self._paper_fill_journal is not None:
                found = self._paper_fill_journal.collect(self._broker, at)
            else:
                found = self._fill_tracker.collect(self._broker, at)
            for raw in found:
                fill = deepcopy(raw)
                key = self._event_key(fill)
                if key in self._observed_fill_ids:
                    continue
                self._observed_fill_ids.add(key)
                if (self._paper_fill_journal is not None and fill.get("filled_at")
                        and datetime.fromisoformat(fill["filled_at"]) <= self._process_fill_start):
                    fill.setdefault("recovered_at", at.isoformat())
                    self._append_unique(self._pending_history_fills, [fill])
                elif not frozen:
                    self._append_unique(self._pending_fills, [fill])
                real_fills.append(fill)
            self._exec.last_fills_error = None
            self._startup_fills_pending = False
        except Exception as exc:
            if simulated or (self._paper_fill_journal is not None
                             and self._paper_fill_journal.requires_restart):
                raise
            log.error("execution collection failed (%s); will retry without advancing fill state",
                      type(exc).__name__, exc_info=True)
            self._exec.last_fills_error = "execution history unavailable; collection will retry next window"

        corporate_actions = []
        drain_ca = getattr(self._broker, "drain_ca_events", None)
        if callable(drain_ca):
            corporate_actions = list(drain_ca())
            if not frozen:
                self._append_unique(self._pending_corporate_actions, corporate_actions)
                # Expose exercise feedback to the model. Other corporate actions remain internal
                # audit events because the paper broker does not provide equivalent feedback.
                for event in corporate_actions:
                    if (event.get("kind") or "exercise") != "exercise":
                        continue
                    fill = {"id": self._event_key(event), "symbol": event.get("occ"),
                            "underlying": event.get("underlying"), "side": "exercise",
                            "status": event.get("action"), "filled_qty": event.get("shares"),
                            "filled_avg_price": event.get("strike"),
                            "settle_px": event.get("settle_px"), "cash_delta": event.get("cash_delta")}
                    if event.get("effective_at"):
                        fill["filled_at"] = event["effective_at"]
                    self._append_unique(self._pending_fills, [fill])
                    real_fills.append(fill)

        if simulated and corporate_actions:
            # Keep expiry deliveries in timestamp order with the session's trades.
            real_fills.sort(key=simulated_fill_key)
            self._pending_fills.sort(key=simulated_fill_key)

        self._roll_session_baseline()
        fee_events = self._collect_fee_events() if not frozen else []
        self._reconciled_at = at
        if initial and simulated:
            self._initial_history = {
                "fills": deepcopy(self._pending_fills), "rejects": deepcopy(self._pending_rejects),
                "fee_events": deepcopy(self._pending_fee_events),
                "corporate_actions": deepcopy(self._pending_corporate_actions)}
            # These executions establish the pre-action account. They are history, not the
            # first strategy window. Seed tracking now so later collection cannot count them.
            real_fills = [dict(fill, recovered_at=at.isoformat()) for fill in real_fills]
            self._clear_pending_accounting()
        self._refresh_fill_feedback(real_fills)
        return {"fills": real_fills, "rejects": rejects, "fee_events": fee_events,
                "corporate_actions": corporate_actions}

    # ── checkpoint / resume ────────────────────────────────────────────────────
    def state(self) -> dict:
        if self._in_step:
            raise RuntimeError("cannot checkpoint an uncommitted environment window")
        return {
            "turn": self._turn, "prev_equity": self._prev_equity,
            "cum_cost": self._cum_cost, "fee_event_cursor": self._fee_event_cursor,
            "scored_cost": self._scored_cost,
            "pending_fills": deepcopy(self._pending_fills),
            "pending_rejects": deepcopy(self._pending_rejects),
            "pending_fee_events": deepcopy(self._pending_fee_events),
            "pending_corporate_actions": deepcopy(self._pending_corporate_actions),
            "pending_history_fills": deepcopy(self._pending_history_fills),
            "observed_fill_ids": sorted(self._observed_fill_ids),
            "initial_history": deepcopy(self._initial_history),
            "reconciled_at": self._reconciled_at.isoformat() if self._reconciled_at else None,
            "terminal_at": self._terminal_at.isoformat() if self._terminal_at else None,
            "terminal_result": deepcopy(self._terminal_result),
            "process_fill_start": self._process_fill_start.isoformat(),
            "startup_fills_pending": self._startup_fills_pending,
            "fill_tracker": self._fill_tracker.state(),
            "last_window_fills": list(self._exec.last_window_fills),
            "last_fills_error": self._exec.last_fills_error,
            "session_date": self._exec.session_date,
            "day_start_equity": self._exec.day_start_equity,
            "day_start_realized": self._exec.day_start_realized,
        }

    def restore(self, state: dict) -> None:
        cost = float(state.get("cum_cost", 0.0))
        actual = float(getattr(self._broker, "cum_cost", 0.0))
        if not math.isfinite(cost) or not math.isclose(cost, actual, rel_tol=0, abs_tol=1e-9):
            raise ValueError("environment cumulative fees disagree with broker ledger")
        cursor = state.get("fee_event_cursor", 0)
        fee_events = self._fee_events()
        if (type(cursor) is not int or not 0 <= cursor <= len(fee_events)
                or (state.get("reconciled_at") is not None and cursor != len(fee_events))):
            raise ValueError("invalid fee event checkpoint cursor")
        turn = state.get("turn", 0)
        if type(turn) is not int or turn < 0:
            raise ValueError("invalid environment turn")
        prev_equity = float(state.get("prev_equity", 0.0))
        if not math.isfinite(prev_equity):
            raise ValueError("invalid previous equity")
        scored_cost = float(state.get("scored_cost", cost))
        if not math.isfinite(scored_cost) or not 0 <= scored_cost <= cost + 1e-9:
            raise ValueError("invalid last scored cumulative cost")
        pending = {}
        for field in ("pending_fills", "pending_rejects", "pending_fee_events",
                      "pending_corporate_actions", "pending_history_fills"):
            entries = state.get(field, [])
            if not isinstance(entries, list) or any(not isinstance(event, dict) for event in entries):
                raise ValueError(f"invalid {field}")
            pending[field] = deepcopy(entries)
        known_fee_events = {self._event_key(event): event for event in fee_events[:cursor]}
        for event in pending["pending_fee_events"]:
            if known_fee_events.get(self._event_key(event)) != event:
                raise ValueError("pending fee event does not match the broker ledger")
        observed = state.get("observed_fill_ids", [])
        if not isinstance(observed, list) or any(not isinstance(key, str) or not key for key in observed):
            raise ValueError("invalid observed fill identities")
        stamps = {}
        for field in ("reconciled_at", "terminal_at", "process_fill_start"):
            value = state.get(field)
            stamp = datetime.fromisoformat(value) if value is not None else None
            if stamp is not None and (stamp.tzinfo is None or stamp.utcoffset() is None):
                raise ValueError(f"invalid timezone in {field}")
            stamps[field] = stamp
        initial_history = state.get("initial_history", {})
        if not isinstance(initial_history, dict):
            raise ValueError("invalid initial event history")
        terminal_result = deepcopy(state.get("terminal_result"))
        if terminal_result is not None:
            if (stamps["terminal_at"] is None or not isinstance(terminal_result, dict)
                    or not isinstance(terminal_result.get("info"), dict)):
                raise ValueError("invalid terminal accounting result")
            terminal_info = terminal_result["info"]
            if (terminal_info.get("net_equity") != prev_equity
                    or terminal_info.get("cum_cost") != scored_cost):
                raise ValueError("terminal result disagrees with the final scored point")
        baselines = {}
        for field in ("day_start_equity", "day_start_realized"):
            value = state.get(field)
            if value is not None:
                value = float(value)
                if not math.isfinite(value):
                    raise ValueError(f"invalid {field}")
            baselines[field] = value
        tracker = FillTracker(self._clock.now())
        tracker.restore(state.get("fill_tracker"))
        self._turn = turn
        self._prev_equity = prev_equity
        self._scored_cost = scored_cost
        self._sync_cost()
        self._fee_event_cursor = cursor
        self._fill_tracker = tracker
        self._pending_fills = pending["pending_fills"]
        self._pending_rejects = pending["pending_rejects"]
        self._pending_fee_events = pending["pending_fee_events"]
        self._pending_corporate_actions = pending["pending_corporate_actions"]
        self._pending_history_fills = pending["pending_history_fills"]
        self._observed_fill_ids = set(observed)
        self._initial_history = deepcopy(initial_history)
        self._reconciled_at = stamps["reconciled_at"]
        self._terminal_at = stamps["terminal_at"]
        self._terminal_result = terminal_result
        self._process_fill_start = stamps["process_fill_start"] or tracker.started_at
        self._startup_fills_pending = bool(state.get("startup_fills_pending", False))
        self._exec.reset()
        self._exec.last_window_fills = list(state.get("last_window_fills", []))
        self._exec.last_fills_error = state.get("last_fills_error")
        self._exec.session_date = state.get("session_date")
        self._exec.day_start_equity = baselines["day_start_equity"]
        self._exec.day_start_realized = baselines["day_start_realized"]

    def clear_fill_feedback(self) -> None:
        """A completed invocation consumed these fills, even at an unscored post-close mark."""
        if self._paper_fill_journal is not None:
            self._paper_fill_journal.ack_feedback(
                [f["id"] for f in self._exec.last_window_fills if f.get("id")])
        self._exec.last_window_fills = []
        # A failed query stays unavailable until a later successful collection, including across
        # closed marks where step() does not run. Delivery alone cannot establish recovery.

    def _refresh_fill_feedback(self, new_fills=()) -> None:
        """Merge undelivered events for the next snapshot, without replaying accounting output.

        journal.feedback() strips projection/display metadata. Preserve an existing recovered_at,
        and only classify otherwise missing old-process executions as recovery. A current-run
        execution remains fills_since_last_decision across as many incomplete windows as needed.
        This list never feeds info['fills']; only fresh broker collection is recorded/scored.
        """
        combined = []
        by_id = {}
        journal_feedback = self._paper_fill_journal.feedback() if self._paper_fill_journal else []
        pending_ids = {fill["id"] for fill in journal_feedback}
        for source in (self._exec.last_window_fills, journal_feedback, new_fills):
            for raw in source:
                fill = dict(raw)
                eid = fill.get("id")
                # Projection and delivery are independent: after a process restart collect()
                # can return an unprojected execution that a previous model already consumed.
                # The journal's acknowledgement is authoritative across both local sources.
                if (self._paper_fill_journal is not None and fill.get("side") != "exercise"
                        and eid not in pending_ids):
                    continue
                previous = combined[by_id[eid]] if eid in by_id else None
                if previous is not None and previous.get("recovered_at"):
                    fill.setdefault("recovered_at", previous["recovered_at"])
                if (self._paper_fill_journal is not None
                        and not fill.get("recovered_at") and fill.get("filled_at")
                        and datetime.fromisoformat(fill["filled_at"]) <= self._process_fill_start):
                    fill["recovered_at"] = self._clock.now().isoformat()
                if eid is not None and eid in by_id:
                    combined[by_id[eid]] = fill
                elif eid is not None or fill not in combined:
                    if eid is not None:
                        by_id[eid] = len(combined)
                    combined.append(fill)
        # A crash may leave the earliest activity unprojected while later ones are
        # already durable. Merging those two batches must retain execution order.
        if getattr(self._broker, "simulated", False):
            combined.sort(key=simulated_fill_key)
        else:
            combined.sort(key=lambda f: (not bool(f.get("filled_at")),
                          datetime.fromisoformat(f["filled_at"]) if f.get("filled_at") else datetime.min,
                          str(f.get("id", ""))))
        self._exec.last_window_fills = combined


    def _roll_session_baseline(self) -> None:
        day = self._clock.session_date() if hasattr(self._clock, "session_date") else None
        if not day or self._exec.session_date == day:
            return
        settle = getattr(self._broker, "settle_costs_through", None)
        if callable(settle):
            settle(settlement_time(self._clock))
        self._sync_cost()
        eq = float(self._broker.get_account().equity)
        rp = self._broker.realized_pl() if hasattr(self._broker, "realized_pl") else 0.0
        self._exec.roll_session(day, eq, float(rp or 0.0))

    def settle_final_day(self) -> float:
        """Settle simulated fees only; the runner must update its final window before recording."""
        settle = getattr(self._broker, "settle_cost_day", None)
        owed = float(settle()) if callable(settle) else 0.0
        self._collect_fee_events()
        return owed

    def finalize_window(self, info: dict, reason: str) -> dict:
        """Include terminal fees in the last real window, with no extra scoring point."""
        return self._window_transaction(lambda: self._finalize_window(info, reason))

    def _finalize_window(self, info: dict, reason: str) -> dict:
        if self._terminal_result is not None:
            saved = self._terminal_result
            if saved["info"].get("final_adjustment", {}).get("reason") != reason:
                raise ValueError("cannot change the reason of a settled terminal window")
            return deepcopy(saved["info"])
        previous_net = float(info["net_equity"])
        previous_cost = float(info["cum_cost"])
        if not getattr(self._broker, "simulated", False):
            # Paper account reads are current broker truth, not historical valuations at
            # the step's cutoff. Freeze that already measured window without rereading NAV.
            out = deepcopy(info)
            out["final_adjustment"] = {"reason": reason, "amount": 0.0}
            self._prev_equity = previous_net
            self._scored_cost = previous_cost
            self._terminal_at = self._reconciled_at
            self._terminal_result = {"info": deepcopy(out)}
            return out
        self._reconcile()
        self.settle_final_day()
        net = float(self._broker.get_account().equity)
        amount = self._cum_cost - previous_cost
        out = deepcopy(info)
        for field, pending in (("fills", self._pending_fills + self._pending_history_fills),
                               ("fee_events", self._pending_fee_events),
                               ("corporate_actions", self._pending_corporate_actions)):
            self._append_unique(out.setdefault(field, []), pending)
        out.setdefault("rejects", []).extend(deepcopy(self._pending_rejects))
        out.update(net_equity=net, gross_equity=net + self._cum_cost,
                   cum_cost=self._cum_cost,
                   window_cost=float(info.get("window_cost", 0.0)) + amount,
                   final_adjustment={"reason": reason, "amount": amount})
        if self._exec.last_fills_error:
            out["fills_error"] = self._exec.last_fills_error
        else:
            out.pop("fills_error", None)
        self._clear_pending_accounting()
        self._prev_equity = net
        self._scored_cost = self._cum_cost
        self._terminal_at = self._reconciled_at
        self._terminal_result = {"info": deepcopy(out)}
        return out

    def _window_transaction(self, operation):
        # A simulation failure must leave a complete window boundary to retry. Paper balances
        # are external truth and cannot be rolled back here.
        snapshot = None
        if getattr(self._broker, "simulated", False):
            snapshot = deepcopy((self._clock.state(), self._broker.state(), self.state(),
                                 self._exec.__dict__))
        self._in_step = True
        try:
            return operation()
        except BaseException:
            if snapshot is not None:
                self._clock.restore(snapshot[0])
                if self._broker.state() != snapshot[1]:
                    self._broker.restore(snapshot[1])
                self.restore(snapshot[2])
                self._exec.__dict__.clear()
                self._exec.__dict__.update(snapshot[3])
            raise
        finally:
            self._in_step = False

    def step(self, actions: list[OrderIntent] | None = None) -> tuple[Observation, bool, dict]:
        return self._window_transaction(lambda: self._step(actions))

    def _step(self, actions: list[OrderIntent] | None = None) -> tuple[Observation, bool, dict]:
        if self._terminal_at is not None:
            raise ValueError("cannot step a settled terminal episode")
        # Pre-observation reconciliation may already have changed positions/fees during a closed
        # gap. Keep the previous SCORED anchors until this real window consumes the whole batch.
        self._turn += 1
        self._pending_rejects.extend(deepcopy(self._exec.rejects))
        self._clock.wait_next_tick()
        self._reconcile()
        if self._clock.is_done():
            self.settle_final_day()
        net_equity = float(self._broker.get_account().equity)
        # Simulated balances are reconciled to a precise ledger cutoff. Paper
        # observations are timestamped when the broker read completes.
        valuation_at = (self._reconciled_at if getattr(self._broker, "simulated", False)
                        else self._clock.now())
        info = {
            "valuation_at": valuation_at.isoformat(),
            "gross_equity": net_equity + self._cum_cost, "net_equity": net_equity,
            "window_cost": self._cum_cost - self._scored_cost, "cum_cost": self._cum_cost,
            "fee_events": deepcopy(self._pending_fee_events),
            "fills": deepcopy(self._pending_fills + self._pending_history_fills),
            "rejects": deepcopy(self._pending_rejects),
            "corporate_actions": deepcopy(self._pending_corporate_actions),
        }
        if self._exec.last_fills_error:
            info["fills_error"] = self._exec.last_fills_error
        # Retain gross equity as a checkpoint reconciliation anchor.
        self._prev_equity = net_equity
        self._scored_cost = self._cum_cost
        self._clear_pending_accounting()
        # Reset tool scratch only. Undelivered feedback outlives both a scoring commit and an
        # incomplete model invocation, and clear_fill_feedback never touches pending accounting.
        self._exec.reset()
        obs = self._obs.build(self._turn, notes=self._notes)
        done = self._clock.is_done() or net_equity <= 0.0
        return obs, done, info
