"""Value paper inventory at minute marks, splitting each minute at broker fill times."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import logging
import math
from pathlib import Path
from zoneinfo import ZoneInfo

from sortinostreet.core.symbols import normalize_symbol
from sortinostreet.data.store import atomic_json
from sortinostreet.evaluation.paper_fills import parse_timestamp, read_jsonl
from sortinostreet.evaluation.trades import contract_multiplier
from sortinostreet.markets.us_equity_hours import sessions_between


_MINUTE = timedelta(minutes=1)
log = logging.getLogger(__name__)


def paper_sessions(card: dict, trace: list[dict]) -> dict[str, tuple[datetime, datetime]]:
    """Intersect exchange hours with the certified execution interval."""
    scoring = card["scoring"]
    if scoring.get("execution_policy") != "owned_paper_orders":
        raise ValueError("missing certified paper execution history")
    start = parse_timestamp(scoring["execution_start"], "execution_start")
    end = parse_timestamp(scoring["executions_through"], "executions_through")
    tz = card["episode"]["market_tz"]
    local = ZoneInfo(tz)
    calendar = sessions_between(start.astimezone(local).date(), end.astimezone(local).date(), tz)
    sessions = {}
    for day in calendar:
        lo, hi = max(day.opens_at, start), min(day.closes_at, end)
        if lo < hi:
            sessions[day.trade_date.isoformat()] = lo, hi
    if set(sessions) != {row["session_date"] for row in trace}:
        raise ValueError("paper decisions and evaluation sessions differ")
    return sessions


def _history(directory, broker, account, day, start, end, symbols, fill_ids):
    """Reuse only a complete capture for this account and these executions."""
    path = directory / "paper_history" / f"{day}.json"
    bounds = [start.isoformat(), end.isoformat()]
    if path.exists():
        saved = json.loads(path.read_text())
        # A just-closed tape may still be delayed. Request it again at
        # settlement before treating a missing tail as a sparse market.
        final_bar = (end.astimezone(timezone.utc) - _MINUTE).replace(second=0, microsecond=0)
        if (saved["bounds"] == bounds and saved["account_identity"] == account
                and all(final_bar.isoformat() in saved["marks"].get(s, {}) for s in symbols)
                and set(saved["fill_ids"]) == fill_ids):
            return saved
    if broker is None:
        raise ValueError("no paper history provider")
    from sortinostreet.brokers.alpaca_valuations import load_session
    data = load_session(broker, start, end, symbols)
    if data["account_identity"] != account:
        raise ValueError("paper valuation account mismatch")
    if set(data["fill_ids"]) != fill_ids:
        raise ValueError("paper account activity differs from certified executions")
    if data["unavailable_symbols"]:
        raise ValueError("paper market history unavailable for held instruments")
    data["bounds"] = bounds
    atomic_json(path, data)
    return data


def cache_closed_session(directory: Path, card: dict, broker, obs) -> None:
    """Capture broker data after the review. Retry incomplete captures at finalization."""
    try:
        scoring = card["scoring"]
        tz = obs.market_tz
        local = obs.as_of.astimezone(ZoneInfo(tz))
        session = sessions_between(local.date(), local.date(), tz)
        if not session or local < session[0].closes_at:
            return
        day = session[0]
        start = max(day.opens_at, parse_timestamp(scoring["execution_start"], "execution_start"))
        end = min(day.closes_at, parse_timestamp(scoring["execution_deadline"], "execution_deadline"))
        if start >= end:
            return
        fills = [f for f in read_jsonl(directory / "audit_ledger.jsonl")
                 if f["side"] in ("buy", "sell") and start <= parse_timestamp(f["filled_at"], "fill") < end]
        symbols = {p.symbol for p in obs.positions} | {f["symbol"] for f in fills}
        if symbols:
            _history(directory, broker, scoring["account_identity"], day.trade_date.isoformat(),
                     start, end, symbols, {f["id"] for f in fills})
    except (OSError, ValueError, TypeError, KeyError) as exc:
        log.warning("Deferred paper valuation collection (%s)", type(exc).__name__)


def _positions(rows):
    positions = {}
    for pos in rows:
        symbol, qty = normalize_symbol(pos["symbol"]), pos["qty"]
        if not symbol or symbol in positions or not math.isfinite(qty) or not qty:
            raise ValueError("invalid paper position")
        positions[symbol] = qty
    return positions


def _apply(book, fill):
    symbol = normalize_symbol(fill["symbol"])
    qty = book.get(symbol, 0) + fill["filled_qty"] * (1 if fill["side"] == "buy" else -1)
    if abs(qty) < 1e-9:
        book.pop(symbol, None)
    else:
        book[symbol] = qty


def _check_snapshots(directory, trace, initial, events):
    """Check inventory, allowing a fill at the observation timestamp on either side of the read."""
    book = initial.copy()
    i = 0
    balances = defaultdict(list)
    for row in trace:
        snap = json.loads((directory / "account_snapshots" / f"{row['turn']:05d}.json").read_text())
        at = parse_timestamp(row["as_of"], "as_of")
        if snap["turn"] != row["turn"] or parse_timestamp(snap["as_of"], "snapshot") != at:
            raise ValueError("paper snapshot time mismatch")
        if not math.isfinite(snap["equity"]) or snap["equity"] <= 0:
            raise ValueError("invalid paper account equity")
        balances[row["session_date"]].append(snap["equity"])
        expected = _positions(snap["positions"])
        while i < len(events) and events[i][0] < at:
            _apply(book, events[i][1])
            i += 1
        while book.keys() != expected.keys() or any(
                not math.isclose(book[s], expected[s], rel_tol=0, abs_tol=1e-8) for s in book):
            if i == len(events) or events[i][0] != at:
                raise ValueError("paper positions differ from certified fills")
            _apply(book, events[i][1])
            i += 1
    return balances


def _validate_activities(activities):
    # Cash movements are already reflected in broker NAV. A settlement date
    # alone cannot locate a split, delivery or transfer within the session.
    for row in activities:
        kind = row["activity_type"]
        if kind in {"DIV", "FEE", "INT", "CSD", "CSW", "ACATC", "JNLC", "CFEE", "DIVNRA", "DIVFT"}:
            continue
        raise ValueError("paper inventory activity lacks a verified effective time")


def build_intervals(directory: Path, card: dict, trace: list[dict], fills: list[dict],
                    sessions: dict, broker) -> list[tuple]:
    scoring = card["scoring"]
    # Portfolio history covers the whole account. An unrelated round trip
    # can disappear between snapshots and still contribute nonzero exposure.
    snapshot = json.loads((directory / "paper_executions.json").read_text())
    if snapshot["external_fill_count"] != 0:
        raise ValueError("paper account contains executions outside this run")
    start = parse_timestamp(scoring["execution_start"], "execution_start")
    end = parse_timestamp(scoring["executions_through"], "executions_through")
    owned = {f["id"] for f in fills}
    for f in read_jsonl(directory / "audit_ledger.jsonl"):
        if (f["side"] in ("buy", "sell") and f["id"] not in owned
                and start <= parse_timestamp(f["filled_at"], "fill") <= end):
            raise ValueError("paper ledger contains executions outside this run")
    initial = scoring["initial_equity"]
    book = _positions(initial["positions"])
    if any(f["side"] not in ("buy", "sell") for f in fills):
        raise ValueError("paper settlement requires verified inventory history")
    events = sorted(((parse_timestamp(f["filled_at"], "filled_at"), f) for f in fills),
                    key=lambda event: event[0])
    balances = _check_snapshots(directory, trace, book, events)
    first_equity = initial["broker_equity_at_start"]
    cash_only = (not book and not fills and all(row["net_equity"] == first_equity for row in trace)
                 and all(v == first_equity for group in balances.values() for v in group))
    last = trace[-1]
    observed = {parse_timestamp(row["valuation_at"], "valuation_at"): row["net_equity"] for row in trace}
    fill_times = {t for t, _ in events}
    rows, prices = [], {}
    cursor = 0
    for day, (start, end) in sessions.items():
        # Fills outside regular hours change the next opening book but get no time weight.
        while cursor < len(events) and events[cursor][0] < start:
            _apply(book, events[cursor][1])
            cursor += 1
        changes = defaultdict(list)
        while cursor < len(events) and events[cursor][0] < end:
            at, fill = events[cursor]
            changes[at].append(fill)
            cursor += 1
        symbols = set(book) | {normalize_symbol(f["symbol"]) for batch in changes.values() for f in batch}
        cuts = {start, end, *changes}
        minute = start.replace(second=0, microsecond=0)
        while minute < end:
            if minute > start:
                cuts.add(minute)
            minute += _MINUTE

        equity, marks = {}, defaultdict(dict)
        if not cash_only:
            ids = {f["id"] for batch in changes.values() for f in batch}
            data = _history(directory, broker, scoring["account_identity"], day, start, end, symbols, ids)
            _validate_activities(data["activities"])
            equity = data["equity"]
            # Account snapshots and minute marks are asynchronous. Reject a
            # unit mismatch across the whole session without equating ticks.
            if equity and (max(equity.values()) * 10 < min(balances[day])
                           or min(equity.values()) > 10 * max(balances[day])):
                raise ValueError("historical paper equity and account snapshots differ in scale")
            for symbol in symbols:
                for stamp, price in sorted(data["marks"][symbol].items()):
                    if parse_timestamp(stamp, "mark") < start:
                        prices[symbol] = price
                    marks[stamp][symbol] = price

        boundaries = sorted(cuts)
        for a, b in zip(boundaries, boundaries[1:]):
            for fill in changes.get(a, ()):
                _apply(book, fill)
            minute = a.astimezone(timezone.utc).replace(second=0, microsecond=0)
            key = minute.isoformat()
            if cash_only:
                nav = first_equity
            elif minute + _MINUTE <= end:
                # All slices of a minute share its broker NAV and closing marks.
                nav = equity.get(key)
                if nav is None:
                    raise ValueError("missing paper minute equity")
                prices.update(marks.get(key, {}))
            elif parse_timestamp(last["valuation_at"], "valuation_at") == end:
                # An incomplete final minute cannot use a future bar.
                nav = last["net_equity"]
            else:
                raise ValueError("missing paper equity at partial-minute cutoff")
            if (not book and b in observed and b not in fill_times
                    and not math.isclose(nav, observed[b], abs_tol=0.01, rel_tol=0)):
                raise ValueError("broker cash balance disagrees with paper minute equity")
            if any(s not in prices or not math.isfinite(prices[s]) or prices[s] <= 0 for s in book):
                raise ValueError("missing held paper mark")
            gross = math.fsum(abs(q) * prices[s] * contract_multiplier({"symbol": s}) for s, q in book.items())
            rows.append((day, a, b, nav, gross, (b - a).total_seconds()))
    return rows
