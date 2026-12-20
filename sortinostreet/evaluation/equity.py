"""Read the recorded scoring contract without inventing a run's starting equity."""
from __future__ import annotations

import copy
from datetime import date, datetime, time, timedelta
import math
from zoneinfo import ZoneInfo

from sortinostreet.core.session import RTH_CLOSE, RTH_OPEN, TradingSession
from sortinostreet.evaluation.paper_fills import parse_timestamp


ACCOUNTING_CONTRACT = {"equity_basis": "broker_net"}


def paper_session_baseline(obs) -> dict:
    """The observed day-opening values used to compute the paper agent's daily P&L."""
    pl = getattr(obs, "pl", None) or {}
    values = {}
    if "session_start_equity" in pl:
        values["day_start_equity"] = pl["session_start_equity"]
    if "realized_pl" in pl and "day_realized_pl" in pl:
        values["day_start_realized"] = round(pl["realized_pl"] - pl["day_realized_pl"], 4)
    return values


def _finite_number(value, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number")
    return number


def validate_initial_equity(initial: dict) -> dict:
    """Validate and copy the actual initial account observation, preserving its timestamp."""
    if not isinstance(initial, dict):
        raise ValueError("initial_equity must be an object")
    stamp = initial.get("as_of")
    if not isinstance(stamp, str):
        raise ValueError("initial_equity.as_of must be an ISO timestamp with a timezone")
    try:
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("initial_equity.as_of must be an ISO timestamp with a timezone") from exc
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("initial_equity.as_of must include a timezone")
    out = copy.deepcopy(initial)
    for field in ("gross_equity", "cum_cost", "net_equity"):
        out[field] = _finite_number(initial.get(field), f"initial_equity.{field}")
    if out["net_equity"] <= 0:
        raise ValueError("initial_equity.net_equity must be positive")
    if not math.isclose(out["gross_equity"] - out["cum_cost"], out["net_equity"],
                        rel_tol=0.0, abs_tol=1e-6):
        raise ValueError("initial_equity must satisfy gross_equity - cum_cost = net_equity")
    return out


def validate_terminal(terminal: dict, *, turn: int | None = None) -> dict:
    """A settled episode is a terminal account, never a pause checkpoint."""
    if not isinstance(terminal, dict):
        raise ValueError("terminal accounting state must be an object")
    out = copy.deepcopy(terminal)
    if out.get("reason") not in ("max_windows", "grid_end", "account_depleted"):
        raise ValueError("unknown terminal accounting reason")
    if type(out.get("turn")) is not int or out["turn"] < 1:
        raise ValueError("terminal turn must identify at least one completed window")
    if turn is not None and out["turn"] != turn:
        raise ValueError("terminal accounting turn does not match the checkpoint/trace")
    for field in ("net_equity", "cum_cost"):
        out[field] = _finite_number(out.get(field), f"terminal.{field}")
    if out["cum_cost"] < 0:
        raise ValueError("terminal cumulative cost cannot be negative")
    return out


def validate_terminal_checkpoint(state: dict) -> dict | None:
    """Verify the final equity baseline and cumulative fee before restoring any component."""
    terminal = state.get("terminal")
    if terminal is None:
        return None
    terminal = validate_terminal(terminal, turn=state.get("turn"))
    env = state.get("env")
    if not isinstance(env, dict):
        raise ValueError("terminal checkpoint lacks its environment accounting state")
    for source, target in (("prev_equity", "net_equity"), ("cum_cost", "cum_cost")):
        amount = _finite_number(env.get(source), f"terminal checkpoint.env.{source}")
        if not math.isclose(amount, terminal[target], rel_tol=0., abs_tol=1e-6):
            raise ValueError(f"terminal checkpoint environment {source} disagrees with terminal {target}")
    return terminal


def uses_session_close(card: dict) -> bool:
    """Scheduled backtests value the final decision at the trading session's close."""
    config = card.get("config", {})
    episode = card.get("episode", {})
    return config.get("mode", episode.get("mode")) == "backtest"


def backtest_sessions(card: dict, trace: list[dict]) -> dict[str, tuple[datetime, datetime]]:
    """Check each scored interval using the recorded session schedule, independent of review time."""
    if not trace or not uses_session_close(card):
        return {}
    sessions = {}
    episode = card.get("episode", {})
    try:
        tz = ZoneInfo(episode.get("market_tz", "America/New_York"))
        opening = time.fromisoformat(episode.get("session_open_local", RTH_OPEN.isoformat()))
        closing = time.fromisoformat(episode.get("session_close_local", RTH_CLOSE.isoformat()))
        interval = episode.get("decision_interval_min", 1)
        if type(interval) is not int or interval <= 0:
            raise ValueError("decision_interval_min must be a positive integer")
        overrides = {}
        for day, start, end in episode.get("session_overrides", ()):
            if day in overrides:
                raise ValueError(f"duplicate session override for {day}")
            overrides[day] = TradingSession(
                date.fromisoformat(day),
                parse_timestamp(start, "session open").astimezone(tz),
                parse_timestamp(end, "session close").astimezone(tz))
    except (TypeError, KeyError, ValueError) as exc:
        raise ValueError(f"invalid backtest schedule: {exc}") from exc

    session = None
    valued = None
    for i, row in enumerate(trace):
        if not isinstance(row, dict) or row.get("market_open") is False:
            raise ValueError(f"window {i} must be a tradable decision")
        label = row.get("session_date")
        day = date.fromisoformat(label) if isinstance(label, str) else None
        if day is None or day.isoformat() != label:
            raise ValueError(f"window {i} requires a YYYY-MM-DD session_date")
        at = parse_timestamp(row.get("as_of"), f"window {i}.as_of")
        if session is None or day != session.trade_date:
            if session is not None:
                if day < session.trade_date or at < valued:
                    raise ValueError(f"window {i} starts an out-of-order session")
                if valued != session.closes_at:
                    raise ValueError(f"window {i - 1}.valuation_at must equal the session close")
            session = overrides.get(label) or TradingSession.for_date(day, tz, opening, closing)
        elif at != valued:
            raise ValueError(f"window {i - 1}.valuation_at must equal the next decision's as_of")
        if not session.is_decision(at, interval):
            raise ValueError(f"window {i}.as_of is outside the decision grid for {label}")
        valued = parse_timestamp(row.get("valuation_at"), f"window {i}.valuation_at")
        if valued <= at or (valued != session.closes_at and not session.is_decision(valued, interval)):
            raise ValueError(f"window {i}.valuation_at must be a later decision or session close on {label}")

        # Each decision label includes its minute close. A partial run covers
        # that last minute, but never includes the bar starting at the close.
        end = min(valued.astimezone(tz) + timedelta(minutes=1), session.closes_at)
        sessions[label] = session.opens_at, end

    terminal = card.get("terminal")
    if terminal is not None:
        reason = validate_terminal(terminal, turn=len(trace))["reason"]
        if reason == "grid_end" and valued != session.closes_at:
            raise ValueError("final valuation_at must equal the session close")
    elif card.get("status") == "completed":
        raise ValueError("completed backtest lacks settled terminal accounting")
    return sessions


def accounting_problems(card: dict, trace: list[dict]) -> list[str]:
    """Verify the broker-net contract every run is scored under."""
    if card.get("accounting") != ACCOUNTING_CONTRACT:
        return ["unknown accounting contract"]
    problems = []
    recorded_initial = card.get("scoring", {}).get("initial_equity")
    if recorded_initial is None and not trace:
        # No baseline or scored windows means there is no accounting to check.
        # Any scored window requires a valid initial baseline.
        return problems
    try:
        initial = validate_initial_equity(recorded_initial)
    except ValueError as exc:
        return [f"invalid accounting baseline: {exc}"]
    try:
        backtest_sessions(card, trace)
    except ValueError as exc:
        problems.append(str(exc))
    previous_cost = initial["cum_cost"]
    fee_ids = set()
    for index, row in enumerate(trace):
        try:
            if not isinstance(row, dict):
                raise ValueError(f"window {index} must be an object")
            values = {key: _finite_number(row.get(key), f"window {index}.{key}")
                      for key in ("gross_equity", "net_equity", "cum_cost", "window_cost")}
            if values["window_cost"] < 0 or values["cum_cost"] < 0:
                raise ValueError(f"window {index} has negative transaction cost")
            # Check equity and fees against the independently recorded cumulative values.
            equations = ((values["gross_equity"] - values["cum_cost"], values["net_equity"],
                          "gross minus cumulative cost must equal net equity"),
                         (values["cum_cost"] - previous_cost, values["window_cost"],
                          "cumulative cost change must equal window cost"))
            for actual, expected, label in equations:
                if not math.isclose(actual, expected, rel_tol=0., abs_tol=1e-4):
                    problems.append(f"window {index}: {label}")
            if "fee_events" in row:
                events = row["fee_events"]
                if not isinstance(events, list):
                    raise ValueError(f"window {index}.fee_events must be a list")
                total = 0.0
                for event in events:
                    if not isinstance(event, dict):
                        raise ValueError("fee event must be an object")
                    event_id = event.get("id")
                    if not isinstance(event_id, str) or not event_id or event_id in fee_ids:
                        raise ValueError("fee event IDs must be nonempty and charged exactly once")
                    fee_ids.add(event_id)
                    amount = _finite_number(event.get("amount"), "fee_event.amount")
                    if amount < 0:
                        raise ValueError("fee event amount cannot be negative")
                    total += amount
                if not math.isclose(total, values["window_cost"], rel_tol=0., abs_tol=1e-6):
                    problems.append(f"window {index}: fee event sum does not equal window cost")
            adjustment = row.get("final_adjustment")
            if adjustment is not None:
                if not isinstance(adjustment, dict):
                    raise ValueError(f"window {index}.final_adjustment must be an object")
                amount = _finite_number(adjustment.get("amount"), "final_adjustment.amount")
                if amount < 0 or amount > values["window_cost"] + 1e-4:
                    raise ValueError("final adjustment must be included in window cost exactly once")
                if index != len(trace) - 1:
                    raise ValueError("a final adjustment cannot precede another scored window")
            previous_cost = values["cum_cost"]
        except (ValueError, TypeError) as exc:
            problems.append(str(exc))
    terminal = card.get("terminal")
    if terminal is None:
        if (card.get("config", {}).get("mode") == "backtest"
                and card.get("status") == "completed" and trace):
            problems.append("completed backtest lacks settled terminal accounting")
        return problems
    try:
        terminal = validate_terminal(terminal, turn=len(trace))
        if not trace:
            raise ValueError("terminal accounting has no scored window")
        last = trace[-1]
        for field in ("net_equity", "cum_cost"):
            if not metric_matches(terminal[field], last.get(field)):
                problems.append(f"terminal {field} does not match the last scored window")
        adjustment = last.get("final_adjustment")
        if not isinstance(adjustment, dict) or adjustment.get("reason") != terminal["reason"]:
            problems.append("terminal reason is missing from the last window's final adjustment")
    except (ValueError, TypeError) as exc:
        problems.append(str(exc))
    return problems


def session_of(row: dict, index: int = 0) -> str:
    """The market-local session a scored window belongs to.

    Use the explicit session date when present; otherwise use the market-local as_of date.
    """
    session = row.get("session_date")
    if isinstance(session, str) and len(session) == 10:
        return session
    stamp = row.get("as_of")
    if not isinstance(stamp, str) or len(stamp) < 10:
        raise ValueError(f"trace window {index} has no session date")
    return stamp[:10]


def daily_curve(card: dict, trace: list[dict]) -> list[float]:
    """The SCORED curve: declared starting capital, then each session's closing net equity.

    One point per trading day, not per decision window. At a 20-minute cadence a session holds
    ~20 windows whose returns are mostly the same position being remarked; treating them as
    independent samples inflates the sample count ~20x and makes any annualized ratio a
    statement about intraday noise. Daily marks are the convention every Sharpe/Sortino
    √252 assumes.

    The first point is the declared baseline, so the curve includes the first day's return.

    Each session contributes its final scored valuation. Scheduled backtests reach
    the exchange close even when the final decision precedes it. A partial session
    contributes the last valuation reached before the run stopped.
    """
    if not isinstance(trace, list):
        raise ValueError("trace must be a list of scored windows")
    backtest_sessions(card, trace)
    curve = []
    initial = card.get("scoring", {}).get("initial_equity")
    if initial is None:
        if trace:
            raise ValueError("scored windows recorded without an initial_equity baseline")
    else:
        curve.append(validate_initial_equity(initial)["net_equity"])
    sessions: dict[str, float] = {}          # insertion-ordered: chronological in a valid trace
    for index, row in enumerate(trace):
        if not isinstance(row, dict):
            raise ValueError(f"trace window {index} must be an object")
        value = _finite_number(row.get("net_equity"), f"trace window {index}.net_equity")
        if row.get("market_open") is False:
            # A closed mark is not a trading day's close; the audit also rejects scoring one.
            continue
        sessions[session_of(row, index)] = value
    curve.extend(sessions.values())
    return curve


def curve_from_records(card: dict, trace: list[dict]) -> list[float]:
    """Per-WINDOW curve: the baseline plus every scored window. Diagnostics only.

    Kept because the trace is the forensic record and a per-window view is useful when reading
    one; `daily_curve` is what scoring and the audit use.
    """
    if not isinstance(trace, list):
        raise ValueError("trace must be a list of scored windows")
    curve = []
    initial = card.get("scoring", {}).get("initial_equity")
    if initial is None:
        if trace:
            raise ValueError("scored windows recorded without an initial_equity baseline")
    else:
        curve.append(validate_initial_equity(initial)["net_equity"])
    for index, row in enumerate(trace):
        if not isinstance(row, dict):
            raise ValueError(f"trace window {index} must be an object")
        curve.append(_finite_number(row.get("net_equity"), f"trace window {index}.net_equity"))
    return curve


def metric_matches(actual, expected, *, key: str = "") -> bool:
    """Numeric tolerance never treats null, booleans, strings or nonfinite values as numbers."""
    # These are calculated from the same binary64 intervals on every read.
    if key in {"average_gross_exposure", "return_per_exposure", "valuation_seconds", "valuation_intervals"}:
        return type(actual) is type(expected) and actual == expected
    numeric = lambda value: isinstance(value, (int, float)) and not isinstance(value, bool)
    if numeric(actual) and numeric(expected):
        try:
            left, right = float(actual), float(expected)
        except OverflowError:
            return False
        return (math.isfinite(left) and math.isfinite(right)
                and math.isclose(left, right, rel_tol=0.0, abs_tol=1e-4))
    return type(actual) is type(expected) and actual == expected
