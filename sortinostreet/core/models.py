"""Shared order, account, market data and observation models."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from sortinostreet.core.symbols import normalize_symbol


# ──────────────────────────────────────────────────────────────────────────
# Enums (the action space)
# ──────────────────────────────────────────────────────────────────────────
class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"
    TRAILING_STOP = "trailing_stop"     # stop that trails price by a $ or % offset


class OrderClass(str, Enum):
    """Order grouping. SIMPLE = a single standalone order (the default). The rest are
    multi-order risk structures the broker manages atomically:
      BRACKET = entry + take-profit + stop-loss (the two exits are OCO to each other);
      OCO     = one-cancels-other, two exits on an EXISTING position (no entry leg);
      OTO     = one-triggers-other: entry, and ONE exit that activates only on entry fill.
    """
    SIMPLE = "simple"
    BRACKET = "bracket"
    OCO = "oco"
    OTO = "oto"


class TimeInForce(str, Enum):
    DAY = "day"
    GTC = "gtc"     # good-till-cancelled
    IOC = "ioc"     # immediate-or-cancel
    FOK = "fok"     # fill-or-kill


class OrderStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    EXPIRED = "expired"


class PositionIntent(str, Enum):
    """Open/close semantics — required for OPTIONS (distinguishes opening a new
    position vs closing an existing one). For equities Alpaca infers it, so the
    equity order path leaves it None."""
    BUY_TO_OPEN = "buy_to_open"
    BUY_TO_CLOSE = "buy_to_close"
    SELL_TO_OPEN = "sell_to_open"
    SELL_TO_CLOSE = "sell_to_close"


# ──────────────────────────────────────────────────────────────────────────
# Action: what the agent submits
# ──────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class OrderIntent:
    """An agent's order request — broker-agnostic, market-agnostic.

    Exactly one of `qty` or `notional` should be set (options use `qty` only —
    whole contracts, no notional). `position_intent` is set only for options.
    The simulated broker resolves equity notional at execution. Market rules
    govern lot sizes.
    """
    symbol: str
    side: Side
    qty: float | None = None            # share/contract count
    notional: float | None = None       # dollar amount (equities only)
    order_type: OrderType = OrderType.MARKET
    limit_price: float | None = None
    stop_price: float | None = None
    time_in_force: TimeInForce = TimeInForce.DAY
    position_intent: PositionIntent | None = None  # options open/close; None for equities
    extended_hours: bool = False        # paper only, for eligible equity limit orders
    description: str | None = None      # agent's stated rationale; echoed back in order responses
    # ── advanced order structure (all optional; None/SIMPLE => a plain single order) ──
    order_class: OrderClass = OrderClass.SIMPLE
    take_profit_limit: float | None = None     # bracket/oto/oco: profit-leg limit price
    stop_loss_stop: float | None = None        # bracket/oto/oco: loss-leg stop trigger
    stop_loss_limit: float | None = None       # optional: make the loss leg a stop-LIMIT
    trail_price: float | None = None           # trailing-stop: $ offset (XOR trail_percent)
    trail_percent: float | None = None         # trailing-stop: % offset

    def __post_init__(self) -> None:
        if (self.qty is None) == (self.notional is None):
            raise ValueError("set exactly one of qty or notional, not both (and not neither)")
        if self.qty is not None and self.qty <= 0:
            raise ValueError(f"qty must be > 0; got {self.qty}")
        if self.notional is not None and self.notional <= 0:
            raise ValueError(f"notional must be > 0; got {self.notional}")
        if self.time_in_force not in (TimeInForce.DAY, TimeInForce.GTC) and (
                self.position_intent is not None or normalize_symbol(self.symbol).startswith("O:")):
            raise ValueError("option orders require time_in_force='day' or 'gtc'")
        self._validate_advanced()

    def _validate_advanced(self) -> None:
        cls = self.order_class
        has_tp = self.take_profit_limit is not None
        has_sl = self.stop_loss_stop is not None
        is_trail = self.order_type is OrderType.TRAILING_STOP
        if self.stop_loss_limit is not None and not has_sl:
            raise ValueError("stop_loss_limit requires a stop_loss_stop trigger")
        if is_trail:
            if cls is not OrderClass.SIMPLE:
                raise ValueError("trailing_stop requires order_class='simple'")
            if (self.trail_price is None) == (self.trail_percent is None):
                raise ValueError("trailing_stop needs exactly one of trail_price or trail_percent")
            if has_tp or has_sl:
                raise ValueError("trailing_stop is a standalone exit; don't add take_profit/stop_loss legs")
            return
        if self.trail_price is not None or self.trail_percent is not None:
            raise ValueError("trail_price/trail_percent only apply to order_type='trailing_stop'")
        if cls is OrderClass.BRACKET:
            if not (has_tp and has_sl):
                raise ValueError("bracket needs BOTH take_profit_limit and stop_loss_stop")
        elif cls is OrderClass.OTO:
            if not (has_tp or has_sl):
                raise ValueError("oto needs one exit leg: take_profit_limit OR stop_loss_stop")
            if has_tp and has_sl:
                raise ValueError("oto takes exactly ONE exit leg (use bracket for two)")
        elif cls is OrderClass.OCO:
            if not (has_tp and has_sl):
                raise ValueError("oco needs BOTH take_profit_limit and stop_loss_stop (two exits on an existing position)")
            if self.order_type is not OrderType.LIMIT:
                raise ValueError("oco order_type must be 'limit' (the take-profit leg is the primary limit)")
        else:   # SIMPLE
            if has_tp or has_sl:
                raise ValueError("take_profit/stop_loss legs require order_class bracket/oto/oco")


# ──────────────────────────────────────────────────────────────────────────
# Broker truth: what the broker reports back (source of truth for PnL)
# ──────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Order:
    id: str
    symbol: str
    side: Side
    qty: float
    status: OrderStatus
    order_type: OrderType
    filled_qty: float = 0.0
    filled_avg_price: float | None = None
    submitted_at: datetime | None = None
    # Timestamp of the actual fill, independently of submission time.
    filled_at: datetime | None = None
    # Timestamp of the latest order-state change, including cancellation or expiry.
    updated_at: datetime | None = None
    limit_price: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)   # broker-native payload


def order_size_fields(order: Order) -> dict:
    """Expose requested dollars until the broker can report a share quantity."""
    amount = (getattr(order, "raw", None) or {}).get("notional")
    if amount is None:
        return {"qty": order.qty}
    qty = order.qty or (order.filled_qty if order.status is OrderStatus.FILLED else None)
    return {"qty": qty, "notional": amount}


@dataclass(frozen=True)
class Position:
    symbol: str
    qty: float                          # signed: negative = short
    avg_entry_price: float
    market_value: float
    unrealized_pl: float
    current_price: float
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Account:
    """Broker account truth, including fees already booked into cash.

    The environment and serializers must not subtract cumulative fees again.
    """
    cash: float
    equity: float                       # broker-reported total equity
    buying_power: float
    currency: str = "USD"
    as_of: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)


# ──────────────────────────────────────────────────────────────────────────
# Market data value objects (all carry the as_of they were resolved at)
# ──────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Bar:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    vwap: float | None = None
    trade_count: int | None = None


@dataclass(frozen=True)
class Bars:
    symbol: str
    timeframe: str                      # "1Min" / "5Min" / "1Day" ...
    bars: list[Bar]
    as_of: datetime                     # PIT boundary: no bar.timestamp > as_of
    # A live bar of any width, including one minute, can still be forming.
    last_bar_complete: bool | None = None
    bar_minutes: int | None = None      # scheduled length, including early closes
    current_minute: str | None = None   # paper session only, never persisted in history


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: float | None                   # None when the source has no bid/ask (e.g. backtest bars-only)
    ask: float | None
    last: float                         # last traded price (headline; reliable when bid/ask stale)
    as_of: datetime                     # decision time
    quote_ts: datetime | None = None    # real observed timestamp of `last` (for freshness/age)
    bid_size: float | None = None
    ask_size: float | None = None
    day_open: float | None = None
    day_high: float | None = None
    day_low: float | None = None
    prev_close: float | None = None     # previous session close (for change / change%)
    volume: float | None = None         # today's volume
    shares_outstanding: float | None = None   # joined-in slow fundamental, for turnover% (volume / shares)

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2 if self.bid and self.ask else self.last


@dataclass(frozen=True)
class NewsItem:
    headline: str
    summary: str
    source: str
    published_at: datetime
    url: str | None = None
    symbols: tuple[str, ...] = ()
    sentiment: float | None = None      # if the source provides it


@dataclass(frozen=True)
class Fundamentals:
    """PIT-safe fundamentals. `filing_date` is the date the data became public —
    the framework guarantees filing_date <= as_of."""
    symbol: str
    period_end: datetime
    filing_date: datetime               # the PIT timestamp that matters
    fiscal_period: str                  # "Q1" / "FY" / "TTM"
    line_items: dict[str, float]        # standardised XBRL-style keys
    as_of: datetime


@dataclass(frozen=True)
class OptionContract:
    """One option contract (chain row or single quote). `symbol` is the OCC
    contract symbol (e.g. AAPL250117C00150000). Quote/greeks are best-effort
    (may be None if the data feed doesn't provide them)."""
    symbol: str                         # OCC symbol
    underlying: str
    option_type: str                    # "call" | "put"
    strike: float
    expiry: str                         # "YYYY-MM-DD"
    bid: float | None = None
    ask: float | None = None
    last: float | None = None
    implied_volatility: float | None = None
    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None
    as_of: datetime | None = None
    # When `last` actually printed. Option bars are SPARSE — a far-from-spot strike can go a whole
    # session without trading — so without this the agent cannot tell a live price from yesterday's
    # and has no basis for widening its own margin on a thin contract. None = the feed did not say.
    last_trade_ts: datetime | None = None


# ──────────────────────────────────────────────────────────────────────────
# Observation: the (thin) snapshot handed to the agent each decision window
# ──────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Observation:
    """Snapshot at the start of a decision window.

    Includes market-local time, session facts, account state, positions, working
    orders, and execution feedback. External research is obtained through tools
    gated by as_of. Working orders remain visible while resting between decisions."""
    as_of: datetime                     # in-universe time == the as_of for all tools
    turn: int
    account: Account
    positions: list[Position]
    market_open: bool
    universe: list[str]                 # symbols the agent may trade
    currency: str = "USD"
    market_tz: str = "UTC"              # IANA tz to PRESENT as_of in (the market's local clock)
    notes: str = ""                     # free-text framing (mode, deadline, ...)
    # Cumulative simulated fees already booked into broker balances; statistics only.
    # Account values must not be reduced by this amount again.
    cum_cost: float = 0.0
    # ── calendar FACTS (from the Clock) — a harness derives its own phase structure from
    # these; the benchmark does not impose one. See core/clock.py.
    # OUTSTANDING at the start of this window: orders still working, and what filled since the
    # previous decision. Empty lists mean "nothing", which is itself information; None means the
    # environment could not answer and the field is omitted rather than shown as an empty truth.
    working_orders: list | None = None
    last_window_fills: list | None = None
    # Realized and day P&L accompany per-position unrealized P&L. Empty means the
    # source cannot report these figures; see core.broker.pl_block.
    pl: dict = field(default_factory=dict)
    session_date: str | None = None      # market-local 'YYYY-MM-DD'
    # Session position within the evaluation horizon.
    session_index: int | None = None     # 1-based trading day of the run
    sessions_total: int | None = None    # trading days in the run
    mark_kind: str = "regular"           # regular | pre_open | post_close | closed
    is_first_decision_of_session: bool = False
    is_last_decision_of_session: bool = False
    last_fills_error: str | None = None


# ──────────────────────────────────────────────────────────────────────────
# WindowExecution: the per-window execution channel (mutable, NOT a value object)
# ──────────────────────────────────────────────────────────────────────────
@dataclass
class WindowExecution:
    """Per-window submission and feedback state shared by tools and environment.

    Order tools submit directly to the broker; the environment owns clock
    advancement, settlement, and account measurement. fills records accepted
    submissions, while last_window_fills contains confirmed executions. rejects
    contains symbol/reason records. cost and cum_cost mirror booked simulated fees
    for reporting; the broker cash ledger owns the debit."""
    placed: list[OrderIntent] = field(default_factory=list)
    fills: list[dict] = field(default_factory=list)
    # CONFIRMED fills of the window just settled, carried across the reset() boundary so the next
    # snapshot can show the agent what executed while it was away. Distinct from `fills` above,
    # which holds accepted SUBMISSIONS of the CURRENT window and is cleared every step.
    last_window_fills: list[dict] = field(default_factory=list)
    rejects: list[dict] = field(default_factory=list)
    cost: float = 0.0
    cum_cost: float = 0.0
    # Session-opening net equity and cumulative realized P&L for daily comparisons.
    # Stamp both at the first session window and retain them across scratch resets.
    session_date: str | None = None       # the market date these baselines belong to
    day_start_equity: float | None = None  # NET equity at that session's first window
    day_start_realized: float | None = None  # cumulative realized P&L at that same instant
    last_fills_error: str | None = None    # unavailable execution history is not "no fills"

    def roll_session(self, date: str, equity: float, realized: float) -> None:
        """Stamp the day baseline once per session. Idempotent within a day, so any caller can
        announce the date without checking first."""
        if date and self.session_date != date:
            self.session_date = date
            self.day_start_equity = equity
            self.day_start_realized = realized

    def reset(self) -> None:
        # per-window scratch only — cum_cost, the day baselines and last_window_fills survive.
        # last_window_fills is deliberately NOT cleared here: env.step() calls reset() and then
        # stamps it, and the next snapshot reads it. Clearing it would empty the very handoff.
        self.placed = []
        self.fills = []
        self.rejects = []
        self.cost = 0.0
