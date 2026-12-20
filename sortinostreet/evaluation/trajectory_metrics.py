"""Evaluate saved runs and structured episode events offline."""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from sortinostreet.evaluation.exposure import time_weighted_exposure
from sortinostreet.evaluation.scorer import score
from sortinostreet.evaluation.trades import execution_counts, trade_stats


REPORT_COLUMNS = [
    "episode_id", "model", "track", "harness", "interval_min", "trading_days",
    "start_equity", "end_equity", "total_return", "annualized_volatility",
    "max_drawdown", "sharpe_annualized", "sortino_annualized", "calmar",
    "trade_win_rate", "num_trades", "fill_activity_count", "average_gross_exposure",
    "return_per_exposure", "n_round_trips", "n_wins", "n_losses",
    "annualization_factor", "annualization_short_sample", "exposure_status",
    "sharpe_status", "sortino_status", "calmar_status", "valuation_seconds", "valuation_intervals",
]


def _number(value, name: str, *, positive: bool = False, nonnegative: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite JSON number")
    if positive and value <= 0:
        raise ValueError(f"{name} must be positive")
    if nonnegative and value < 0:
        raise ValueError(f"{name} must be nonnegative")
    return float(value)


def _text(value, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _instant(value, name: str) -> datetime:
    value = _text(value, name)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must include a UTC offset")
    return parsed


def _session(value) -> str:
    value = _text(value, "session_date")
    try:
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError
    except ValueError as exc:
        raise ValueError("session_date must have YYYY-MM-DD form") from exc
    return value


def _schedules(header: dict) -> dict[str, tuple[datetime, datetime]]:
    result = {}
    sessions = header.get("evaluation_sessions")
    if sessions is None:
        return result
    if not isinstance(sessions, list) or not sessions:
        raise ValueError("evaluation_sessions must be a nonempty list")
    for row in sessions:
        if not isinstance(row, dict):
            raise ValueError("evaluation_sessions entries must be objects")
        session = _session(row.get("session_date"))
        if session in result:
            raise ValueError(f"duplicate scheduled session: {session}")
        opened = _instant(row.get("open"), "session open")
        closed = _instant(row.get("close"), "session close")
        # A session may open the previous evening. Its close defines the trade date.
        paper = header.get("track") == "paper"
        if closed.date().isoformat() != session or (paper and opened.date() != closed.date()):
            raise ValueError(f"session boundaries disagree with session_date: {session}")
        if not timedelta(0) < closed - opened <= timedelta(days=1):
            raise ValueError(f"session open must be within one day before close: {session}")
        result[session] = opened, closed
    ordered = sorted(result)
    if any(result[a][1] > result[b][0] for a, b in zip(ordered, ordered[1:])):
        raise ValueError("scheduled sessions overlap or are out of date order")
    return result


def evaluate_episode(path: str | Path) -> dict:

    path = Path(path)
    header = None
    closes = {}
    intervals = []
    executions = []
    corporate_actions = []
    sequence_presence = set()
    event_counts = defaultdict(int)
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError("event must be an object")
                kind = _text(event.get("type"), "event type")
                event_counts[kind] += 1
                if kind == "episode":
                    if header is not None or sum(event_counts.values()) != 1:
                        raise ValueError("one episode header must be the first event")
                    header = event
                    for key in ("episode_id", "model", "track", "harness"):
                        _text(header.get(key), key)
                    _number(header.get("initial_equity"), "initial_equity", positive=True)
                    interval = header.get("interval_min")
                    if interval is not None and (type(interval) is not int or interval <= 0):
                        raise ValueError("interval_min must be a positive integer or null")
                    if header.get("annualization", 252) != 252:
                        raise ValueError("paper metric annualization must be 252")
                    if header.get("initial_positions"):
                        raise ValueError("FIFO calculation requires a flat initial account")
                    continue
                if header is None:
                    raise ValueError("episode header must precede other events")
                if kind == "daily_close":
                    session = _session(event.get("session_date"))
                    if session in closes:
                        raise ValueError(f"duplicate daily close: {session}")
                    at = _instant(event.get("at"), "daily_close.at")
                    net = _number(event.get("net_equity"), "daily_close.net_equity")
                    closes[session] = at, net
                elif kind == "valuation_interval":
                    session = _session(event.get("session_date"))
                    start = _instant(event.get("start"), "valuation_interval.start")
                    end = _instant(event.get("end"), "valuation_interval.end")
                    duration = (end - start).total_seconds()
                    if duration <= 0:
                        raise ValueError("valuation interval must have positive duration")
                    if "duration_seconds" in event:
                        supplied = _number(event["duration_seconds"], "duration_seconds", positive=True)
                        if abs(supplied - duration) > 2e-6:
                            raise ValueError("duration_seconds disagrees with interval timestamps")
                        duration = supplied
                    net = _number(event.get("net_equity"), "valuation_interval.net_equity", positive=True)
                    gross = _number(event.get("gross_position_value"), "gross_position_value", nonnegative=True)
                    intervals.append((session, start, end, net, gross, duration))
                elif kind == "corporate_action":
                    action = event.get("action")
                    if not isinstance(action, dict):
                        raise ValueError("corporate_action.action must be an object")
                    if action.get("kind") == "split":
                        _text(action.get("symbol"), "split.symbol")
                        _number(action.get("ratio"), "split.ratio", positive=True)
                    if (action.get("kind") in ("split", "exercise", "assignment")
                            or action.get("action") in ("exercise", "assignment", "expire_worthless")):
                        _text(action.get("event_id"), "inventory action event_id")
                        at = _instant(action.get("effective_at"), "inventory action effective_at")
                        if "at" in event and _instant(event["at"], "corporate_action.at") != at:
                            raise ValueError("corporate action timestamp disagrees with effective_at")
                    corporate_actions.append(action)
                elif kind == "execution":
                    fill = event.get("fill")
                    if not isinstance(fill, dict):
                        raise ValueError("execution.fill must be an object")
                    for key in ("id", "order_id", "symbol"):
                        _text(fill.get(key), f"execution.fill.{key}")
                    if fill.get("side") not in ("buy", "sell"):
                        raise ValueError("execution side must be buy or sell")
                    at = _instant(fill.get("filled_at"), "execution.fill.filled_at")
                    _number(fill.get("filled_qty"), "filled_qty", positive=True)
                    _number(fill.get("filled_avg_price"), "filled_avg_price", nonnegative=True)
                    sequence = event.get("execution_sequence")
                    sequence_presence.add(sequence is not None)
                    if sequence is not None and (type(sequence) is not int or sequence < 0):
                        raise ValueError("execution_sequence must be a nonnegative integer")
                    executions.append((sequence, at, fill))
            except (ValueError, TypeError, OverflowError) as exc:
                raise ValueError(f"{path.name}:{line_number}: {exc}") from exc
    if header is None:
        raise ValueError(f"{path.name}: missing episode header")
    if not closes:
        raise ValueError(f"{path.name}: no daily_close records")
    schedules = _schedules(header)
    if not schedules:
        raise ValueError(f"{path.name}: evaluation_sessions are required to validate daily sampling")
    if set(schedules) != set(closes):
        raise ValueError(f"{path.name}: scheduled sessions and daily closes differ")
    dates = sorted(closes)
    if any(closes[a][0] >= closes[b][0] for a, b in zip(dates, dates[1:])):
        raise ValueError(f"{path.name}: daily closes are not chronological")
    if header["track"] not in ("backtest", "paper"):
        raise ValueError(f"{path.name}: track must be backtest or paper")
    offset = header.get("daily_mark_offset_minutes", 0)
    if type(offset) is not int or offset != 0:
        raise ValueError(f"{path.name}: invalid daily mark offset for {header['track']}")
    for session in dates:
        if closes[session][0] != schedules[session][1]:
            raise ValueError(f"{path.name}: daily close must equal session close: {session}")
    if len(sequence_presence) > 1:
        raise ValueError(f"{path.name}: execution_sequence must be present on every execution or none")
    if True in sequence_presence:
        executions.sort(key=lambda entry: entry[0])
        if [row[0] for row in executions] != list(range(len(executions))):
            raise ValueError(f"{path.name}: execution_sequence must be consecutive starting at zero")

    executions.sort(key=lambda entry: entry[1])
    fills = [row[2] for row in executions]
    orders = {}
    for fill in fills:
        identity = fill["symbol"], fill["side"]
        if fill["order_id"] in orders and orders[fill["order_id"]] != identity:
            raise ValueError(f"{path.name}: an order ID has conflicting symbol or side")
        orders[fill["order_id"]] = identity
    exposure, exposure_status, seconds, interval_count = time_weighted_exposure(intervals, schedules)
    metrics = score([header["initial_equity"], *(closes[d][1] for d in dates)],
                    **execution_counts(fills), periods_per_year=252,
                    trades=trade_stats(fills, corporate_actions=corporate_actions),
                    average_gross_exposure=exposure)
    metrics.update({key: header.get(key) for key in ("episode_id", "model", "track", "harness", "interval_min")})
    metrics.update(first_session=dates[0], last_session=dates[-1],
                   exposure_status=exposure_status, valuation_seconds=seconds,
                   valuation_intervals=interval_count, input_file=path.name,
                   event_counts=dict(event_counts),
                   fifo_order="execution_time_then_recorded_sequence" if True in sequence_presence else "execution_time_then_file_order",
                   split_adjustments=sum(action.get("kind") == "split" for action in corporate_actions))
    return metrics


def _evaluate_input(path: Path) -> dict:
    if path.name != "run_card.json":
        return evaluate_episode(path)
    from sortinostreet.evaluation.run_scoring import score_run_directory
    result = score_run_directory(path.parent)
    card = result.card
    if card["status"] != "completed":
        raise ValueError(f"{path.parent.name} is not a completed run")
    return {**result.metrics, "episode_id": card["run_id"], "model": card["llm"]["model"],
            "track": card["config"]["mode"], "harness": card["harness"],
            "interval_min": card["episode"]["decision_interval_min"], "input_file": path.name}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Recompute metrics offline from saved runs or episode events.")
    parser.add_argument("input", type=Path, help="Run directory, results directory or episode JSONL file")
    parser.add_argument("--output", type=Path, default=Path("metrics"), help="Output directory (default: metrics)")
    args = parser.parse_args(argv)
    if args.input.is_dir():
        paths = sorted(args.input.rglob("run_card.json"))
        if not paths:
            paths = sorted(p for p in args.input.rglob("*.jsonl") if p.name != "provenance_events.jsonl")
    else:
        paths = [args.input]
    if not paths:
        parser.error("no runs or episode files found")
    try:
        rows = [_evaluate_input(path) for path in paths]
        if len({row["episode_id"] for row in rows}) != len(rows):
            raise ValueError("input contains duplicate episode IDs")
        args.output.mkdir(parents=True, exist_ok=True)
        (args.output / "metrics.json").write_text(json.dumps(rows, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
        with (args.output / "metrics.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=REPORT_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        print(f"Cannot calculate metrics: {exc}", file=sys.stderr)
        return 1
    print(f"Calculated {len(rows)} episode(s): {args.output / 'metrics.csv'} and {args.output / 'metrics.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
