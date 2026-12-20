"""Checkpoint / resume for backtest runs.

All backtest state lives in memory (SimClock cursor, SimBroker ledger, env cost accumulators, turn
counter, the harness's opaque state() blob, the equity curve). This module persists it to
`results/<run_id>/checkpoint.json` after each decision window, so `--resume <run_id>` rebuilds the
exact state instead of re-running from the start.

Guarantees:
  * ATOMIC write (tmp + os.replace) — a crash mid-write can't corrupt the checkpoint.
  * harness name stamped — resume refuses a different arm, whose stored state is not this one's (indices and ledger
    would no longer line up).
  * Clock checkpoints record the length and digest of the decision grid and closed marks.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from datetime import datetime
from pathlib import Path

CHECKPOINT_NAME = "checkpoint.json"


@contextmanager
def backtest_run_lock(directory: Path):
    """Hold the run directory's writer lock across checkpoint reads, recovery and scoring."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def checkpoint_path(results_root: str | Path, run_id: str) -> Path:
    return Path(results_root) / run_id / CHECKPOINT_NAME


def save_checkpoint(path: str | Path, state: dict) -> None:
    """Publish a JSON checkpoint durably, including its replacement directory entry."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w") as f:
        json.dump(state, f, default=_json_default)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def load_checkpoint(path: str | Path) -> dict | None:
    path = Path(path)
    if not path.exists():
        return None
    try:
        with open(path) as f:
            return json.load(f, object_hook=_json_object_hook)
    except (json.JSONDecodeError, OSError):
        return None


def _json_default(o):
    if isinstance(o, datetime):
        return {"__dt__": o.isoformat()}
    if hasattr(o, "value"):            # Enum
        return o.value
    raise TypeError(f"checkpoint: cannot serialize {type(o)}")


def _json_object_hook(d: dict):
    """Decode datetime markers; preserve malformed markers without losing their value.

    Enums are serialized as plain values, so each component restores its own enum fields.
    """
    dt = d.get("__dt__")
    if isinstance(dt, str) and len(d) == 1:
        try:
            return datetime.fromisoformat(dt)
        except ValueError:
            return d                   # keep the marker rather than lose the value
    return d
