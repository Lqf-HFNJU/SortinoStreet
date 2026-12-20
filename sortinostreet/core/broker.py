"""Broker account, position, execution, and order interfaces.

Paper accounts are maintained by the brokerage; simulated accounts are maintained
by SimBroker. Both expose balances inclusive of their booked trading fees. Scoring
reads broker equity directly."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from sortinostreet.core.clock import Clock
from sortinostreet.core.models import Account, Order, OrderIntent, Position


class PaperReconciliationError(RuntimeError):
    """Paper execution evidence is incomplete and the broker operation may have succeeded."""


def exposure_block(positions, net_equity) -> dict:
    """Compute gross and net position exposure relative to equity.

    Gross exposure sums absolute market values; net exposure keeps their signs.
    Return an empty dictionary when equity cannot support a meaningful ratio."""
    net = round(sum(p.market_value or 0 for p in positions), 2)
    gross = round(sum(abs(p.market_value or 0) for p in positions), 2)
    out = {"positions_value": net}
    if net_equity:
        out["gross_exposure"] = round(gross / net_equity, 3)
        out["net_exposure"] = round(net / net_equity, 3)
    return out


def pl_block(broker, execution, net_equity) -> dict:
    """Build the P&L fields shared by snapshots and account tools.

    Realized P&L records trading results before fees. Cash, equity, buying power,
    and day_pl include booked fees. Unavailable running totals and session baselines
    are omitted. The input equity is already fee-inclusive."""
    out: dict = {}
    rp = broker.realized_pl() if hasattr(broker, "realized_pl") else None
    if rp is not None:
        out["realized_pl"] = round(rp, 4)
    if execution is not None and getattr(execution, "day_start_equity", None) is not None:
        out["session_start_equity"] = round(execution.day_start_equity, 4)
        # Both endpoints are fee-inclusive broker equity.
        out["day_pl"] = round((net_equity or 0.0) - execution.day_start_equity, 4)
        if rp is not None and execution.day_start_realized is not None:
            out["day_realized_pl"] = round(rp - execution.day_start_realized, 4)
    if rp is None and out:
        # Explain unavailable realized P&L separately from day_pl, which also includes
        # changes in open positions.
        out["realized_pl_note"] = ("this broker does not report a cumulative realized P&L, so "
                                   "realized_pl / day_realized_pl are absent rather than guessed. "
                                   "day_pl is the change in spendable equity and INCLUDES unrealized "
                                   "moves on open positions; reconcile closed trades from your fills.")
    return out


class Broker(ABC):
    # Local matchers own checkpointable account state and support rollback. External
    # brokers do not. A broker without this attribute is treated as external.
    simulated = False

    # ── truth reads ───────────────────────────────────────────────────────
    @abstractmethod
    def get_account(self) -> Account:
        """Account snapshot (equity/cash/buying_power). Truth source for scoring."""

    @abstractmethod
    def get_positions(self) -> list[Position]:
        ...

    @abstractmethod
    def get_orders(self, *, open_only: bool = False, limit: int | None = None) -> list[Order]:
        """`limit=None`: the broker's natural listing. `limit=N`: the N most RECENT orders, newest
        first — the shape Alpaca's own endpoint returns, so both modes answer the same question."""
        ...

    def get_fill_events(self, *, after: datetime, until: datetime) -> list[dict] | None:
        """Executed quantities/prices in (after, until], with stable execution and order IDs.

        None means this broker only exposes cumulative orders; the environment derives deltas
        from those. An empty list means the query succeeded with no executions. Failures MUST
        raise so unavailable data is not presented as a confirmed absence of fills.
        """
        return None

    # ── actions ───────────────────────────────────────────────────────────
    @abstractmethod
    def submit_order(self, intent: OrderIntent) -> Order:
        """Submit one order. Returns the broker's accepted/rejected Order.
        ALL pre-trade gating happens BEFORE this is called, in the order tool
        (tools/order.py): universe, option contract-existence, order-type/price
        completeness, whole-contract + tick legality, position_intent vs. holdings,
        MarketRules.round_size + can_execute. The Environment is not on the submit
        path (env.step ignores its `actions`). A broker reports only its OWN
        rejections here (buying power, not shortable, ...)."""

    @abstractmethod
    def cancel_order(self, order_id: str) -> None:
        ...

    def close_position(self, symbol: str, *, qty: float | None = None,
                       percentage: float | None = None) -> Order:
        """Liquidate (part of) a position by share qty OR percentage (one of them).
        Default raises NotImplementedError; brokers that support position-close
        override it (AlpacaBroker, SimBroker). Returns the resulting Order."""
        raise NotImplementedError("this broker does not support close_position")

    def realized_pl(self) -> float | None:
        """Cumulative realized P&L since the run began, GROSS of trading cost (the env layer owns
        cost). None when the broker cannot report it — Alpaca exposes no such running total, so the
        paper arm answers None and the tool omits the field rather than inventing a zero."""
        return None


    # ── matching (backtest only) ──────────────────────────────────────────
    @abstractmethod
    def settle(self, clock: Clock) -> None:
        """Advance fills.
        paper: no-op (Alpaca's server already matched).
        backtest: walk pending orders through the bars and update positions/cash,
                  including the configured fees. The environment only measures the
                  resulting fee-inclusive equity."""
