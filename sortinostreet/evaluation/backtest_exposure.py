"""Rebuild simulated cash and inventory from executions, then mark each held minute.

A decision timestamp names the minute whose close is visible. The exchange close
is a separate reconciliation point: expiry delivery and closing fees affect the
next session's starting inventory and cash, never the preceding minute.
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from sortinostreet.core.symbols import normalize_symbol
from sortinostreet.data.providers.asof import rth_mask, to_market_index
from sortinostreet.data.store import Store
from sortinostreet.evaluation.paper_fills import parse_timestamp
from sortinostreet.evaluation.trades import contract_multiplier, corporate_actions_from_trace
from sortinostreet.markets.us_equity_hours import RegularSchedule, equity_trade_date


_MINUTE = timedelta(minutes=1)


def _check(actual, expected, field: str, tolerance=1e-6) -> None:
    if (type(expected) not in (int, float) or not math.isfinite(expected)
            or not math.isclose(actual, expected, rel_tol=0, abs_tol=tolerance)):
        raise ValueError(f"backtest {field} mismatch")


def _events(trace, fills):
    """Sort by effective instant, with inventory actions before same-minute trades."""
    events = []
    seen = set()

    def record(kind, event, stamp, identity):
        if not identity or (kind, identity) in seen:
            raise ValueError(f"missing or duplicate {kind} identifier")
        seen.add((kind, identity))
        at = parse_timestamp(stamp, kind)
        if at.second or at.microsecond:
            raise ValueError("simulator events must be minute-aligned")
        events.append((at, kind, event))

    for action in corporate_actions_from_trace(trace):
        kind = action.get("kind")
        if kind == "expiry_order":
            continue  # Cancelling a resting order does not move cash or inventory.
        if kind not in ("split", "dividend", "exercise"):
            raise ValueError("unsupported backtest corporate action")
        record(kind, action, action["effective_at"], action["event_id"])
    for fill in fills:
        if fill["side"] == "exercise":
            # FIFO validation has matched this feedback to the inventory action.
            if ("exercise", fill["id"]) not in seen:
                raise ValueError("missing backtest settlement action")
            continue
        record("fill", fill, fill["filled_at"], fill["id"])
    for row in trace:
        for fee in row.get("fee_events", []):
            record("fee", fee, fee["at"], fee["id"])
    priority = {"split": 0, "dividend": 1, "exercise": 2, "fill": 3, "fee": 4}
    return sorted(events, key=lambda e: (e[0], priority[e[1]], e[2].get("fill_sequence", 0)))


def _ledger(initial, trace, fills, labels, closing):
    """Keep sparse, timestamped balance histories. Entries are inclusive at their label."""
    cash = initial
    balances = []
    inventory = defaultdict(list)
    splits = defaultdict(list)

    def quantity(symbol):
        return inventory[symbol][-1][1] if inventory[symbol] else 0.0

    def move(symbol, delta):
        qty = quantity(symbol) + delta
        inventory[symbol].append((at, qty if abs(qty) >= 1e-9 else 0.0))

    for at, kind, event in _events(trace, fills):
        if at > labels[-1]:
            raise ValueError("backtest event after final valuation")
        if kind == "fee":
            if event["amount"] < 0:
                raise ValueError("invalid backtest fee")
            cash -= event["amount"]
        elif kind == "fill":
            if at not in labels or closing[labels.get_loc(at)]:
                raise ValueError("execution outside backtest trading hours")
            qty, price = event["filled_qty"], event["filled_avg_price"]
            if (event["side"] not in ("buy", "sell") or qty <= 0 or price < 0
                    or not math.isfinite(qty) or not math.isfinite(price)):
                raise ValueError("invalid backtest execution")
            signed = qty if event["side"] == "buy" else -qty
            move(normalize_symbol(event["symbol"]), signed)
            cash -= signed * price * contract_multiplier(event)
        elif kind == "split":
            symbol, ratio = event["symbol"], event["ratio"]
            before = quantity(symbol)
            _check(before, event["qty_before"], "pre-split quantity", 1e-9)
            _check(before * ratio, event["qty_after"], "post-split quantity", 1e-9)
            inventory[symbol].append((at, before * ratio))
            splits[symbol].append((at, date.fromisoformat(event["ex_date"]), ratio))
        elif kind == "dividend":
            qty = quantity(event["symbol"])
            _check(qty, event["qty"], "dividend quantity", 1e-9)
            # The displayed cash_delta rounds to four places. Preserve fractional cents.
            amount = qty * event["cash_per_share"]
            _check(round(amount, 4), event["cash_delta"], "dividend payment")
            cash += amount
        else:
            occ = normalize_symbol(event["occ"])
            qty, shares = quantity(occ), event["shares"]
            if not qty:
                raise ValueError("option settlement without inventory")
            delivery = 0 if event["action"] == "expire_worthless" else qty * (100 if occ[-9] == "C" else -100)
            _check(delivery, shares, "option delivery")
            move(occ, -qty)
            if shares:
                move(event["underlying"], shares)
            amount = -shares * event["strike"]
            _check(round(amount, 4), event["cash_delta"], "option cash movement")
            cash += amount
        balances.append((at, cash))
    return balances, inventory, splits


def _sample(history, initial, labels):
    """Select the last change at or before each label, including simultaneous fills."""
    if not history:
        return np.full(len(labels), initial, dtype=float)
    times, values = zip(*history)
    return np.array((initial, *values), dtype=float)[pd.DatetimeIndex(times).searchsorted(labels, side="right")]


def _marks(store, schedule, symbol, labels, closing, splits, manifest):
    """Read one tape per held instrument, with separate closing-mark selection."""
    option = symbol.startswith("O:")
    if store is None:
        raise ValueError("missing backtest market data")
    path = store.option_bars(symbol) if option else store.bars(symbol, "1min")
    if manifest and "files" in manifest:
        from sortinostreet.data.acquisition.context import sha256_file

        files = manifest["files"]
        entry = files.get(path.relative_to(store.root).as_posix(), {})
        managed = manifest.get("acquisition", {}).get("owner") == "sortinostreet-acquisition"
        if (managed or "sha256" in entry) and entry.get("sha256") != sha256_file(path):
            raise ValueError(f"held marks differ from dataset manifest for {symbol}")
    frame = store.read_df(path)
    if frame is None or frame.empty or "close" not in frame:
        raise ValueError(f"missing held marks for {symbol}")
    index = frame.index
    if (not isinstance(index, pd.DatetimeIndex) or index.hasnans
            or not index.is_monotonic_increasing or not index.is_unique):
        raise ValueError(f"invalid minute index for {symbol}")
    index = to_market_index(frame, schedule.tz).index
    utc = index.tz_convert("UTC")
    if not utc.equals(utc.floor("min")):
        raise ValueError(f"unaligned minute index for {symbol}")
    selected = index.searchsorted(labels, side="right") - 1
    if closing.any():
        # SimBroker marks close balances from the final regular print only.
        regular = np.flatnonzero(rth_mask(index, schedule))
        hits = index[regular].searchsorted(labels[closing], side="left") - 1
        if (hits < 0).any():
            raise ValueError(f"missing regular close for {symbol}")
        selected[closing] = regular[hits]
    if (selected < 0).any():
        raise ValueError(f"missing held marks for {symbol}")
    prices = frame["close"].to_numpy(dtype=float)[selected]
    if (not np.isfinite(prices).all() or (prices < 0).any()
            or (not option and (prices == 0).any())):
        raise ValueError(f"invalid held marks for {symbol}")
    for at, day, ratio in splits:
        # A prior-evening overnight print may already use the new share units.
        stale = np.fromiter((equity_trade_date(t) < day for t in index[selected]), dtype=bool)
        prices[stale & (labels >= at)] /= ratio
    return prices


def _reconcile(directory, card, trace, labels, cash, equity, positions):
    """Compare every saved decision, post-window NAV and terminal broker balance."""
    points = {label: i for i, label in enumerate(labels)}
    for row in trace:
        turn = row["turn"]
        snapshot = directory / "account_snapshots" / f"{turn:05d}.json"
        if not snapshot.is_file():
            raise ValueError("missing backtest account snapshot")
        state = json.loads(snapshot.read_text())
        at = parse_timestamp(row["as_of"], "as_of")
        if state["turn"] != turn or parse_timestamp(state["as_of"], "snapshot") != at:
            raise ValueError("backtest snapshot time mismatch")
        i = points[at]
        _check(cash[i], state["cash"], "snapshot cash")
        _check(equity[i], state["equity"], "snapshot equity")
        actual = positions[at]
        for pos in state["positions"]:
            _check(actual.pop(pos["symbol"], 0), pos["qty"], "snapshot shares", 1e-9)
        if actual:
            raise ValueError("backtest snapshot missing held positions")
        end = parse_timestamp(row["valuation_at"], "valuation_at")
        _check(equity[points[end]], row["net_equity"], "window equity")

    checkpoint = directory / "checkpoint.json"
    if card.get("terminal"):
        _check(equity[-1], card["terminal"]["net_equity"], "terminal equity")
        if checkpoint.is_file():
            saved = json.loads(checkpoint.read_text())
            broker = saved["broker"]
            if saved["turn"] != len(trace) or parse_timestamp(broker["last_ts"], "last_ts") != labels[-1]:
                raise ValueError("backtest checkpoint time mismatch")
            _check(cash[-1], broker["cash"], "checkpoint cash")
            actual = positions[labels[-1]]
            for symbol, pos in broker["pos"].items():
                _check(actual.pop(symbol, 0), pos["qty"], "checkpoint shares", 1e-9)
            if actual:
                raise ValueError("backtest checkpoint missing held positions")


def build_intervals(directory: Path, card: dict, trace: list[dict], fills: list[dict],
                    sessions: dict[str, tuple[datetime, datetime]],
                    store: Store | None) -> list[tuple[str, datetime, datetime, float, float, float]]:
    """Mark regular minutes, carrying earlier prices across gaps without looking forward."""
    if not sessions or not trace:
        return []
    episode = card["episode"]
    final = parse_timestamp(trace[-1]["valuation_at"], "valuation_at")
    minutes, closing, dates = [], [], []
    for day, (start, end) in sorted(sessions.items()):
        at = start
        while at < end:
            minutes.append(at)
            closing.append(False)
            dates.append(day)
            at += _MINUTE
        if end <= final:
            minutes.append(end)
            closing.append(True)
            dates.append(day)
    labels = pd.to_datetime(minutes, utc=True)
    if not labels.is_unique or not labels.is_monotonic_increasing or labels[-1] != final:
        raise ValueError("backtest valuation range mismatch")
    closing = np.array(closing)
    initial = card["scoring"]["initial_equity"]["net_equity"]
    balances, inventory, splits = _ledger(initial, trace, fills, labels, closing)
    cash = _sample(balances, initial, labels)
    equity, gross = cash.copy(), np.zeros(len(labels))
    decisions = [parse_timestamp(row["as_of"], "as_of") for row in trace] + [final]
    positions = {t: {} for t in decisions}
    indices = labels.get_indexer(decisions)
    if (indices < 0).any():
        raise ValueError("backtest decision outside valuation range")
    manifest = store.read_manifest() if inventory and store else None
    schedule = RegularSchedule.from_manifest(manifest or {}, episode["market_tz"])
    for symbol, history in inventory.items():
        qty = _sample(history, 0.0, labels)
        held = np.abs(qty) > 1e-9
        if not held.any():
            continue
        px = _marks(store, schedule, symbol, labels[held], closing[held], splits[symbol], manifest)
        values = qty[held] * px * contract_multiplier({"symbol": symbol})
        equity[held] += values
        gross[held] += np.abs(values)
        for t, q in zip(decisions, qty[indices]):
            if abs(q) > 1e-9:
                positions[t][symbol] = q

    if not np.isfinite(equity).all() or (equity <= 0).any() or not np.isfinite(gross).all():
        raise ValueError("invalid backtest valuation")
    _reconcile(directory, card, trace, labels, cash, equity, positions)
    return [(dates[i], t, t + _MINUTE, float(equity[i]), float(gross[i]), 60.0)
            for i, t in enumerate(minutes) if not closing[i]]
