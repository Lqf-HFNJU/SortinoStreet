"""Time-weighted gross exposure and the local evidence used to reproduce it."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple

from sortinostreet.data.store import Store
from sortinostreet.evaluation.equity import backtest_sessions, uses_session_close
from sortinostreet.evaluation.paper_fills import parse_timestamp


log = logging.getLogger(__name__)
_FILE = "valuations.parquet"
_MINUTE = timedelta(minutes=1)
_COLUMNS = ("session_date", "start", "end", "net_equity", "gross_position_value")


class Exposure(NamedTuple):
    value: float | None = None
    status: str = "valuation_intervals_unavailable"
    seconds: float = 0.0
    intervals: int = 0


def time_weighted_exposure(intervals: list[tuple], sessions: dict) -> Exposure:
    """Average gross / NAV over contiguous intervals, including time in cash."""
    if not intervals:
        return Exposure()
    next_start = {day: start for day, (start, _) in sessions.items()}
    weighted, durations = [], []
    for day, start, end, net, gross, duration in sorted(intervals, key=lambda row: row[1]):
        if day not in sessions or start != next_start[day] or end > sessions[day][1]:
            raise ValueError(f"valuation intervals overlap or have a gap: {day}")
        if (end <= start or duration <= 0 or not math.isfinite(duration)
                or abs((end - start).total_seconds() - duration) > 2e-6):
            raise ValueError("invalid valuation interval duration")
        if (not math.isfinite(net) or net <= 0 or not math.isfinite(gross) or gross < 0
                or not math.isfinite(gross / net * duration)):
            raise ValueError("invalid gross position value or net equity")
        weighted.append(gross / net * duration)
        durations.append(duration)
        next_start[day] = end
    if any(next_start[day] != end for day, (_, end) in sessions.items()):
        raise ValueError("valuation intervals do not cover all sessions")
    seconds = math.fsum(durations)
    return Exposure(math.fsum(weighted) / seconds, "ok", seconds, len(intervals))


def _sessions(card, trace):
    if uses_session_close(card):
        return backtest_sessions(card, trace)
    from sortinostreet.evaluation.paper_exposure import paper_sessions
    return paper_sessions(card, trace)


def _inputs_digest(directory, card, trace, fills):
    """Bind valuations to the account and its financial events across resumes."""
    fields = ("session_date", "as_of", "valuation_at", "net_equity", "fee_events", "corporate_actions")
    windows = [{k: row.get(k) for k in fields} for row in trace]
    evidence = [card["run_id"], card["scoring"], windows, fills]
    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True, allow_nan=False).encode())
    snapshots = directory / "account_snapshots"
    paths = [snapshots / f"{row['turn']:05d}.json" for row in trace]
    if uses_session_close(card):
        checkpoint = directory / "checkpoint.json"
        if card.get("terminal") and checkpoint.exists():
            paths.append(checkpoint)
    else:
        paths.append(directory / "paper_executions.json")
        paths.extend(sorted((directory / "paper_history").glob("*.json")))
    for path in paths:
        digest.update(path.relative_to(directory).as_posix().encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _check_grid(rows, sessions, fills, paper):
    """Every minute boundary and each intraminute execution must be represented."""
    cuts = set()
    if paper:
        for fill in fills:
            at = parse_timestamp(fill["filled_at"], "filled_at")
            if at.second or at.microsecond:
                cuts.add(at)
    boundaries = set()
    for day, start, end, *_ in rows:
        boundary = start.replace(second=0, microsecond=0) + _MINUTE
        if day not in sessions or end > min(boundary, sessions[day][1]):
            raise ValueError("valuation interval crosses a minute or session boundary")
        if start.second or start.microsecond:
            if start != sessions[day][0] and start not in cuts:
                raise ValueError("unexpected intraminute valuation")
            boundaries.add(start)
    if any(any(a < at < b for a, b in sessions.values()) for at in cuts - boundaries):
        raise ValueError("missing valuation boundary at a paper fill")


def _save(path: Path, rows: list[tuple]) -> str:
    import pyarrow as pa
    import pyarrow.parquet as pq

    stamp = pa.timestamp("us", tz="UTC")
    types = (pa.string(), stamp, stamp, pa.float64(), pa.float64())
    table = pa.table({name: pa.array([r[i] for r in rows], type=kind)
                      for i, (name, kind) in enumerate(zip(_COLUMNS, types))})
    temporary = path.with_suffix(".parquet.tmp")
    try:
        pq.write_table(table, temporary)
        digest = hashlib.sha256(temporary.read_bytes()).hexdigest()
        os.replace(temporary, path)
        return digest
    finally:
        temporary.unlink(missing_ok=True)


def prepare_valuations(directory: Path, card: dict, trace: list[dict], fills: list[dict],
                       *, broker=None) -> tuple[Exposure, dict]:
    """Materialize evidence once at settlement. Keep other metrics if inputs are incomplete."""
    path = directory / _FILE
    path.unlink(missing_ok=True)
    if not trace:
        return Exposure(status="no_scored_windows"), {"status": "no_scored_windows"}
    try:
        sessions = _sessions(card, trace)
        if not sessions:
            return Exposure(status="no_regular_session"), {"status": "no_regular_session"}
        paper = not uses_session_close(card)
        if paper:
            from sortinostreet.evaluation.paper_exposure import build_intervals
            rows = build_intervals(directory, card, trace, fills, sessions, broker)
        else:
            from sortinostreet.evaluation.backtest_exposure import build_intervals
            cfg = card["config"]["backtest"]
            store = Store(Path(cfg["datasets_root"]) / cfg["dataset"])
            rows = build_intervals(directory, card, trace, fills, sessions, store)
        _check_grid(rows, sessions, fills, paper)
        exposure = time_weighted_exposure(rows, sessions)
        if exposure.value is None:
            raise ValueError("no valuation intervals")
        return exposure, {"status": exposure.status, "file": _FILE,
                          "inputs_sha256": _inputs_digest(directory, card, trace, fills),
                          "sha256": _save(path, rows)}
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, AttributeError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) and str(exc) else type(exc).__name__
        log.warning("Average gross exposure unavailable: %s", reason)
        return Exposure(), {"status": "valuation_intervals_unavailable", "reason": reason}


def read_exposure(directory: Path, card: dict, trace: list[dict], fills: list[dict],
                  evidence: dict) -> Exposure:
    """Score saved evidence offline. A missing or damaged published file fails audit."""
    path = directory / _FILE
    if "metric_observations" in card and "status" not in evidence:
        raise ValueError("missing valuation evidence metadata")
    status = evidence.get("status", "valuation_intervals_unavailable")
    if status != "ok":
        if path.exists() or status not in {"valuation_intervals_unavailable", "no_scored_windows",
                                          "no_regular_session"}:
            raise ValueError("inconsistent valuation evidence")
        if status == "valuation_intervals_unavailable" and evidence and not evidence.get("reason"):
            raise ValueError("missing reason for unavailable valuations")
        if (status == "no_scored_windows" and trace) or (status == "no_regular_session" and _sessions(card, trace)):
            raise ValueError("valuation status conflicts with scored windows")
        return Exposure(status=status)
    import pyarrow as pa
    import pyarrow.parquet as pq

    if evidence.get("file") != _FILE or evidence.get("inputs_sha256") != _inputs_digest(directory, card, trace, fills):
        raise ValueError("valuation inputs differ from the run records")
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != evidence.get("sha256"):
        raise ValueError("valuations.parquet checksum mismatch")
    table = pq.read_table(pa.BufferReader(payload))
    if tuple(table.column_names) != _COLUMNS or not table.num_rows:
        raise ValueError("invalid valuation table")
    rows = [(d, a, b, v, g, (b - a).total_seconds())
            for d, a, b, v, g in zip(*(table[k].to_pylist() for k in _COLUMNS))]
    sessions = _sessions(card, trace)
    _check_grid(rows, sessions, fills, not uses_session_close(card))
    return time_weighted_exposure(rows, sessions)
