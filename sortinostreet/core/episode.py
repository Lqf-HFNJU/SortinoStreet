"""Frozen, resolved configuration of a benchmark episode.

The spec records the market, tradable universe, data identity, decision grid,
fee schedule, network policy, and scoring settings. Harness prompts, model choice,
and memory settings are recorded separately. Resolved values make configuration
differences inspectable; a dataset name alone does not verify dataset contents."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Mapping

from sortinostreet.core.clock import DEFAULT_POST_CLOSE_LAG_MIN, DEFAULT_PRE_OPEN_LEAD_MIN
from sortinostreet.core.session import RTH_CLOSE, RTH_CLOSE_MIN, RTH_OPEN, RTH_OPEN_MIN

# US equity annualization uses daily marks and 252 trading sessions per year.
TRADING_DAYS_PER_YEAR = 252
SESSION_MINUTES = RTH_CLOSE_MIN - RTH_OPEN_MIN


def periods_per_year() -> float:
    """Annualization factor for daily equity marks: trading sessions per year.

    US equity runs use 252 sessions and the corresponding square-root scaling for
    daily return ratios, independently of decision cadence."""
    return float(TRADING_DAYS_PER_YEAR)


@dataclass(frozen=True)
class EpisodeSpec:
    # ── the world ────────────────────────────────────────────────────────────
    mode: Literal["paper", "backtest"] = "backtest"
    market: str = "us_equity"
    market_tz: str = "America/New_York"
    currency: str = "USD"
    calendar: str = "nyse"

    # ── the tradable world, RESOLVED (never a path) ──────────────────────────
    universe: tuple[str, ...] = ()
    dataset: str = ""

    # ── the decision grid ────────────────────────────────────────────────────
    start_date: str = ""
    end_date: str = ""
    decision_interval_min: int = 5
    session_open_local: str = RTH_OPEN.isoformat(timespec="minutes")
    session_close_local: str = RTH_CLOSE.isoformat(timespec="minutes")
    session_overrides: tuple[tuple[str, str, str], ...] = ()  # trade date, actual open, close
    session_marks: bool = True            # inject pre-open / post-close (non-trading) marks
    pre_open_lead_min: int = DEFAULT_PRE_OPEN_LEAD_MIN
    post_close_lag_min: int = DEFAULT_POST_CLOSE_LAG_MIN
    regular_hours_only: bool = True
    span_trading_days: int | None = None
    max_windows: int | None = None

    # ── account & costs ──────────────────────────────────────────────────────
    starting_cash: float = 100_000.0
    margin_multiplier: float = 4.0
    cost_enabled: bool = True
    cost_model: str | None = None
    fee_schedule: Mapping[str, Any] = field(default_factory=dict)   # disclosure obligation

    # ── information environment & permissions ────────────────────────────────
    network_policy: Literal["allowed", "forbidden"] = "forbidden"   # backtest ⇒ always forbidden
    closed_orders: Literal["queue", "reject"] = "reject"
    options_available: bool = False
    macro_filter_method: str = "rules"
    macro_filter_model: str = ""
    row_budget_max: int = 500

    # ── derived ──────────────────────────────────────────────────────────────
    @property
    def allowed_capabilities(self) -> frozenset:
        """Derive the permitted tool capabilities from the episode's network policy.

        Every harness can use local computation and manage its own state."""
        caps = {"compute", "agent_state"}
        if self.network_policy == "allowed":
            caps.add("network")
        return frozenset(caps)

    def periods_per_year(self) -> float:
        """Sessions per year — the daily curve's annualization factor, same in both modes."""
        return periods_per_year()

    def last_decision_local(self) -> str:
        """Return the final intraday decision time in market-local HH:MM form.

        The grid advances from the session open and stops strictly before the close;
        a 60-minute US equity cadence therefore ends at 15:30."""
        try:
            h, m = (int(x) for x in str(self.session_open_local).split(":"))
            ch, cm = (int(x) for x in str(self.session_close_local).split(":"))
        except (ValueError, AttributeError):
            return str(self.session_close_local)
        open_min, close_min = h * 60 + m, ch * 60 + cm
        step = int(self.decision_interval_min or 0)
        duration = (close_min - open_min) % (24 * 60)
        if step <= 0 or not duration:
            return self.session_open_local
        n = (duration - 1) // step
        last = (open_min + n * step) % (24 * 60)
        return f"{last // 60:02d}:{last % 60:02d}"

    @classmethod
    def from_config(cls, cfg, profile, universe, clock=None, cost_model=None) -> "EpisodeSpec":
        """Resolve episode settings from Config, the market profile, universe, and clock."""
        uni = tuple(universe or ())
        bt = getattr(cfg, "backtest", None)
        session = getattr(cfg, "trading_session", None)
        is_bt = getattr(cfg, "mode", "paper") == "backtest"
        interval = int(getattr(bt, "decision_interval_min", 5)) if is_bt else _tick_minutes(
            getattr(cfg, "tick", "5min"))
        span = None
        if clock is not None:
            try:
                span = clock.run_span_days()
            except Exception:
                span = None
        cost = getattr(cfg, "cost", None)
        mf = getattr(cfg, "macro_filter", None)
        return cls(
            mode=getattr(cfg, "mode", "paper"),
            market=getattr(profile, "name", getattr(cfg, "market", "us_equity")),
            market_tz=getattr(profile, "timezone", "America/New_York"),
            currency=getattr(profile, "currency", "USD"),
            calendar=getattr(profile, "calendar", "nyse"),
            universe=uni,
            dataset=(getattr(bt, "dataset", "") if is_bt else ""),
            start_date=(getattr(bt, "start_date", "") if is_bt else ""),
            end_date=(getattr(bt, "end_date", "") if is_bt else ""),
            decision_interval_min=interval,
            session_overrides=getattr(clock, "session_overrides", ()) if is_bt else (),
            session_marks=not getattr(cfg, "ignore_market_hours", False),
            pre_open_lead_min=getattr(session, "pre_open_lead_min", DEFAULT_PRE_OPEN_LEAD_MIN),
            post_close_lag_min=getattr(session, "post_close_lag_min", DEFAULT_POST_CLOSE_LAG_MIN),
            regular_hours_only=not getattr(cfg, "ignore_market_hours", False),
            span_trading_days=span,
            max_windows=getattr(cfg, "max_windows", None),
            starting_cash=float(getattr(cfg, "starting_cash", 100_000.0)),
            margin_multiplier=float(getattr(bt, "margin_multiplier", 4.0)) if is_bt else 4.0,
            cost_enabled=bool(getattr(cost, "enabled", True)),
            cost_model=getattr(cost, "model", None),
            # Different fee schedules define separate episodes for result comparison.
            fee_schedule=(cost_model.fee_schedule()
                          if cost_model is not None and hasattr(cost_model, "fee_schedule")
                          else {}),
            # Backtests limit research to the replay dataset.
            network_policy=("forbidden" if is_bt else "allowed"),
            closed_orders=("reject" if is_bt else "queue"),
            options_available=bool(getattr(profile, "option_data", None)),
            macro_filter_method=getattr(mf, "method", "rules"),
            macro_filter_model=getattr(mf, "model", ""),
        )


def _tick_minutes(tick: str) -> int:
    """Parse the paper decision cadence as an integer number of minutes.

    Use the shared core.timeutil parser and raise for an unsupported cadence."""
    from sortinostreet.core.timeutil import duration_minutes
    mins = duration_minutes(str(tick))
    if mins != int(mins):
        raise ValueError(f"tick {tick!r} is not a whole number of minutes ({mins})")
    return int(mins)
