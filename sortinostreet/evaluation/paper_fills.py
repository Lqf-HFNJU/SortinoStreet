"""Durable paper execution ingestion and crash recovery, independent of a process/run ID.

The broker remains the account truth. This journal only makes execution audit/feedback durable:
poll the same fixed interval across restarts, persist whole successful batches, then project each
activity into exactly one run ledger. The caller must reserve before writing a trace/ledger and
commit after those writes have been flushed and fsynced. Call recover_writes before collecting on
startup. Delivery acknowledgement is independent of projection: a durable execution may be
shown before the next scored window. No broker mutation is performed here.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import math
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from sortinostreet.evaluation.trades import contract_multiplier


_STABLE = ("id", "order_id", "symbol", "side", "filled_qty", "filled_avg_price")
_OUTPUTS = {"trace.jsonl", "audit_ledger.jsonl", "recovered_fills.jsonl"}


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _aware(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def parse_timestamp(value, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be an ISO timestamp")
    return _aware(datetime.fromisoformat(value.replace("Z", "+00:00")), name)


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    with path.open() as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError("row is not an object")
            except (ValueError, TypeError) as exc:
                raise ValueError(f"cannot recover torn/invalid JSONL {path}:{number}; original preserved") from exc
            rows.append(value)
    return rows


def _identifier(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _run_id(value) -> str:
    value = _identifier(value, "run_id")
    if value in (".", "..") or Path(value).name != value or "/" in value or "\\" in value:
        raise ValueError("run_id must be one directory name")
    return value


def normalize_fill(value: dict) -> dict:
    if not isinstance(value, dict):
        raise ValueError("fill must be an object")
    for key in ("id", "order_id", "symbol", "side"):
        _identifier(value.get(key), f"fill {key}")
    if value["side"] not in ("buy", "sell"):
        raise ValueError("journal requires normalized buy/sell fills")
    for key in ("filled_qty", "filled_avg_price"):
        number = value.get(key)
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise ValueError(f"fill {key} must be numeric")
        if not math.isfinite(number) or number <= 0:
            raise ValueError(f"fill {key} must be finite and positive")
    parse_timestamp(value.get("filled_at"), "fill filled_at")
    # Reject non-JSON values and NaN even in audit metadata, and sever references to caller data.
    return json.loads(json.dumps(value, allow_nan=False))


def same_execution(left: dict, right: dict) -> bool:
    """Compare the immutable economics of a fill across broker, ledger and snapshot."""
    return (all(left.get(key) == right.get(key) for key in _STABLE)
            and contract_multiplier(left) == contract_multiplier(right)
            and parse_timestamp(left.get("filled_at"), "filled_at")
            == parse_timestamp(right.get("filled_at"), "filled_at"))


def _projection(value: dict) -> dict:
    if not isinstance(value, dict):
        raise ValueError("projection must be an object")
    _run_id(value.get("run_id"))
    if value.get("turn") is None and value.get("kind") == "recovery":
        pass
    elif isinstance(value.get("turn"), bool) or not isinstance(value.get("turn"), int):
        raise ValueError("projection turn must be an integer")
    _identifier(value.get("kind"), "projection kind")
    if value.get("state") not in ("pending", "complete"):
        raise ValueError("projection state must be pending or complete")
    if set(value) != {"run_id", "turn", "kind", "state"}:
        raise ValueError("unexpected projection fields")
    return dict(value)


class PaperFillJournal:
    """One exclusively locked journal per exact broker account identity and benchmark."""

    def __init__(self, results_root, *, account_identity: str, benchmark_id: str,
                 since: datetime, run_id: str, resume_scope: str | None = None):
        self._root = Path(results_root)
        self.run_id = _run_id(run_id)
        scope_identity = {"account_identity": _identifier(account_identity, "account_identity"),
                          "benchmark_id": _identifier(benchmark_id, "benchmark_id")}
        self.scope = hashlib.sha256(json.dumps(scope_identity, sort_keys=True,
                                              separators=(",", ":")).encode()).hexdigest()
        if resume_scope is not None and self.scope != resume_scope:
            raise ValueError("paper resume requires the original Alpaca account and benchmark ID")
        self._identity = {"key": self.scope, **scope_identity}
        directory = self._root / "_paper_fills"
        self.path = directory / f"{self.scope}.json"
        self._append_path = directory / f"{self.scope}.append.json"
        if resume_scope is None:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif not self.path.is_file():
            raise ValueError("paper resume requires the original fill journal in the results directory")
        self._lock = None
        self._poisoned = False
        requested_since = _aware(since, "since")
        fd = os.open(directory / f"{self.scope}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self._lock = os.fdopen(fd, "a+")
        try:
            try:
                fcntl.flock(self._lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("paper fill journal is already locked for this account/benchmark") from exc
            if resume_scope is not None or self.path.exists():
                with self.path.open() as stream:
                    self._state = self._validate(json.load(stream))
            else:
                self._state = {"scope": self._identity,
                               "since": requested_since.isoformat(), "events": {}}
                self._write_atomic(self._state)
            self.since = parse_timestamp(self._state["since"], "journal since")
        except BaseException:
            self.close()
            raise

    def _validate(self, state: dict) -> dict:
        if not isinstance(state, dict):
            raise ValueError("paper fill journal must be an object")
        if state.get("scope") != self._identity:
            raise ValueError("paper fill journal account/benchmark identity mismatch")
        since = parse_timestamp(state.get("since"), "journal since")
        if not isinstance(state.get("events"), dict):
            raise ValueError("journal events must be an object")
        for eid, entry in state["events"].items():
            if not isinstance(entry, dict):
                raise ValueError("journal event must be an object")
            value = normalize_fill(entry.get("fill"))
            if value["id"] != eid or parse_timestamp(value["filled_at"], "filled_at") <= since:
                raise ValueError("journal fill identity or fixed boundary mismatch")
            parse_timestamp(entry.get("observed_at"), "observed_at")
            _run_id(entry.get("observed_run_id"))
            if entry.get("projection") is not None:
                _projection(entry["projection"])
            if not isinstance(entry.get("feedback_pending"), bool):
                raise ValueError("journal feedback_pending must be a boolean")
        return {"scope": state["scope"], "since": state["since"], "events": state["events"]}

    def _open(self):
        if self._lock is None:
            raise RuntimeError("paper fill journal is closed")
        if self._poisoned:
            raise RuntimeError("journal write failed; close and reopen before retrying")

    def _write_atomic(self, state: dict, *, path: Path | None = None):
        path = self.path if path is None else path
        payload = (json.dumps(state, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
        fd, name = tempfile.mkstemp(prefix=f".{self.scope}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            _sync_directory(path.parent)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def _save(self, state: dict):
        if state == self._state:
            return
        try:
            self._write_atomic(state)
        except BaseException:
            # A failed directory fsync leaves durability uncertain. Keep the in-memory
            # state and require a reopen before retrying the write.
            self._poisoned = True
            raise
        self._state = state

    def snapshot(self) -> dict:
        return copy.deepcopy(self._state)

    @property
    def requires_restart(self) -> bool:
        """A failed durable commit may have replaced disk state; reopen before any retry."""
        return self._poisoned

    def collect(self, broker, until: datetime) -> list[dict]:
        self._open()
        until = _aware(until, "until")
        if until < self.since:
            raise ValueError("fill query until precedes fixed since")
        rows = broker.get_fill_events(after=self.since, until=until)
        if not isinstance(rows, list):
            raise ValueError("paper journal requires a complete list of execution activities")
        state = copy.deepcopy(self._state)
        seen = set()
        observed = datetime.now(timezone.utc).isoformat()
        for raw in rows:
            value = normalize_fill(raw)
            eid = value["id"]
            if eid in seen:
                raise ValueError("duplicate fill ID within broker batch")
            seen.add(eid)
            if not self.since < parse_timestamp(value["filled_at"], "filled_at") <= until:
                raise ValueError("broker fill outside requested fixed interval")
            old = state["events"].get(eid)
            if old is not None:
                if not same_execution(old["fill"], value):
                    raise ValueError(f"broker changed immutable execution fields for {eid}")
                # Status may change with the order; retain the originally ingested event.
            else:
                state["events"][eid] = {"fill": value, "observed_at": observed,
                                         "observed_run_id": self.run_id, "projection": None,
                                         "feedback_pending": True}
        self._save(state)
        pending = [entry["fill"] for entry in self._state["events"].values()
                   if entry["projection"] is None
                   and parse_timestamp(entry["fill"]["filled_at"], "filled_at") <= until]
        return copy.deepcopy(sorted(pending, key=lambda f: (parse_timestamp(f["filled_at"], "filled_at"), f["id"])))

    def _entries(self, fills, state):
        if not isinstance(fills, list):
            raise ValueError("fills must be a list")
        entries, seen = [], set()
        for raw in fills:
            value = normalize_fill(raw)
            eid = value["id"]
            if eid in seen:
                raise ValueError("duplicate fill ID in projection request")
            seen.add(eid)
            entry = state["events"].get(eid)
            if entry is None or not same_execution(entry["fill"], value):
                raise ValueError(f"projection fill differs from durable event {eid}")
            entries.append(entry)
        return entries

    def reserve(self, fills: list[dict], turn: int | None, kind: str = "window"):
        self._open()
        projection = _projection({"run_id": self.run_id, "turn": turn, "kind": kind, "state": "pending"})
        state = copy.deepcopy(self._state)
        for entry in self._entries(fills, state):
            if entry["projection"] not in (None, projection):
                raise ValueError("fill already reserved or projected elsewhere")
            entry["projection"] = dict(projection)
        self._save(state)

    def commit(self, fills: list[dict]):
        self._open()
        state = copy.deepcopy(self._state)
        for entry in self._entries(fills, state):
            projection = entry["projection"]
            if projection is None or projection["run_id"] != self.run_id:
                raise ValueError("cannot commit an unreserved fill or another run's reservation")
            if projection["state"] == "pending":
                projection["state"] = "complete"
        self._save(state)

    def feedback(self) -> list[dict]:
        """Durably collected executions awaiting a successful invocation's acknowledgement."""
        self._open()
        fills = [entry["fill"] for entry in self._state["events"].values()
                 if entry["feedback_pending"]]
        return copy.deepcopy(sorted(fills, key=lambda f: (parse_timestamp(f["filled_at"], "filled_at"), f["id"])))

    def ack_feedback(self, ids: list[str]):
        self._open()
        if not isinstance(ids, list):
            raise ValueError("feedback IDs must be a list")
        state = copy.deepcopy(self._state)
        for eid in ids:
            _identifier(eid, "feedback ID")
            if eid not in state["events"]:
                raise ValueError(f"unknown feedback ID {eid}")
            entry = state["events"][eid]
            entry["feedback_pending"] = False
        self._save(state)

    def append_rows(self, filename: str, rows: list[dict], *, run_id: str | None = None) -> None:
        """Persist the exact bytes before appending, including windows without executions."""
        self._open()
        if not rows:
            return
        if filename not in _OUTPUTS or not all(isinstance(row, dict) for row in rows):
            raise ValueError("invalid paper output file or rows")
        if self._append_path.exists():
            raise RuntimeError("unfinished paper output append; reopen and recover first")
        run = self.run_id if run_id is None else _run_id(run_id)
        path = self._root / run / filename
        payload = "".join(json.dumps(row, default=str) + "\n" for row in rows)
        offset = path.stat().st_size if path.exists() else 0
        if offset:
            with path.open("rb") as stream:
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    read_jsonl(path)  # A complete final object may lack its newline.
                    payload = "\n" + payload
        intent = {"scope": self.scope, "run_id": run, "file": filename,
                  "offset": offset, "payload": payload}
        try:
            self._write_atomic(intent, path=self._append_path)
            self._finish_append(intent)
        except BaseException:
            self._poisoned = True
            raise

    def _finish_append(self, intent: dict) -> None:
        if (not isinstance(intent, dict) or intent.get("scope") != self.scope
                or not isinstance(intent.get("file"), str) or intent["file"] not in _OUTPUTS
                or type(intent.get("offset")) is not int
                or intent["offset"] < 0 or not isinstance(intent.get("payload"), str)
                or not intent["payload"].endswith("\n")):
            raise ValueError("invalid pending paper output append")
        lines = intent["payload"].removeprefix("\n").splitlines()
        if not lines or any(not isinstance(json.loads(line), dict) for line in lines):
            raise ValueError("invalid pending paper output JSONL")
        path = self._root / _run_id(intent.get("run_id")) / intent["file"]
        payload = intent["payload"].encode("utf-8")
        offset = intent["offset"]
        size = path.stat().st_size if path.exists() else 0
        written = size - offset
        if not 0 <= written <= len(payload):
            raise ValueError(f"pending append offset conflicts with {path}; original preserved")
        if written:
            with path.open("rb") as stream:
                stream.seek(offset)
                if stream.read() != payload[:written]:
                    raise ValueError(f"pending append bytes conflict with {path}; original preserved")
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "ab") as stream:
            stream.write(payload[written:])
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(path.parent)
        self._append_path.unlink()
        _sync_directory(self._append_path.parent)

    def recover_writes(self):
        """Resolve pending projections from durable outputs; never rewrite traces or equity."""
        self._open()
        if self._append_path.exists():
            self._finish_append(json.loads(self._append_path.read_bytes()))
        state = copy.deepcopy(self._state)
        cache, appends, durable = {}, {}, set()
        for eid, entry in state["events"].items():
            projection = entry["projection"]
            if projection is None or projection["state"] == "complete":
                continue
            run = projection["run_id"]
            if run not in cache:
                directory = self._root / run
                cache[run] = (read_jsonl(directory / "audit_ledger.jsonl"),
                              read_jsonl(directory / "trace.jsonl"),
                              read_jsonl(directory / "recovered_fills.jsonl"))
            ledger, trace, recovered = cache[run]
            ledger_matches = [(row, row.get("turn")) for row in ledger if row.get("id") == eid]
            trace_matches = []
            if projection["kind"] == "recovery":
                trace_matches = [(row, row.get("turn")) for row in recovered if row.get("id") == eid]
            else:
                for row in trace:
                    values = row.get("fills", [])
                    if not isinstance(values, list):
                        raise ValueError(f"invalid trace fills in run {run}")
                    trace_matches.extend((value, row.get("turn")) for value in values
                                         if isinstance(value, dict) and value.get("id") == eid)
            if len(ledger_matches) > 1 or len(trace_matches) > 1:
                raise ValueError(f"duplicate projection for fill {eid} in run {run}")
            for value, turn in ledger_matches + trace_matches:
                if turn != projection["turn"] or not same_execution(entry["fill"], normalize_fill(value)):
                    raise ValueError(f"existing output conflicts with pending fill {eid}")
            if ledger_matches or trace_matches:
                target = self._root / run
                if not ledger_matches:
                    source = trace_matches[0][0]
                    row = dict(source) if projection["kind"] == "recovery" else {
                        "turn": projection["turn"], **source}
                    appends.setdefault(target / "audit_ledger.jsonl", []).append(row)
                else:
                    durable.add(target / "audit_ledger.jsonl")
                if projection["kind"] == "recovery":
                    if not trace_matches:
                        appends.setdefault(target / "recovered_fills.jsonl", []).append(dict(ledger_matches[0][0]))
                    else:
                        durable.add(target / "recovered_fills.jsonl")
                elif trace_matches:
                    durable.add(target / "trace.jsonl")
                projection["state"] = "complete"
            else:
                entry["projection"] = None
        # All existing output is validated before any writes. If an append/save fails, reopening
        # sees the earlier durable ledger IDs and finishes without appending duplicates.
        for path, rows in appends.items():
            self.append_rows(path.name, rows, run_id=path.parent.name)
        for path in durable:
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
        for directory in {path.parent for path in durable}:
            _sync_directory(directory)
        self._save(state)

    def seed(self, events: list[dict], projections: dict):
        """Idempotently import verified history; missing projections remain available to collect."""
        self._open()
        if not isinstance(events, list) or not isinstance(projections, dict):
            raise ValueError("seed requires an event list and projection map")
        state = copy.deepcopy(self._state)
        seen = set()
        observed = datetime.now(timezone.utc).isoformat()
        for raw in events:
            value = normalize_fill(raw)
            eid = value["id"]
            if eid in seen or parse_timestamp(value["filled_at"], "filled_at") <= self.since:
                raise ValueError("seed duplicate ID or event before fixed boundary")
            seen.add(eid)
            desired = projections.get(eid)
            if desired is not None:
                desired = _projection({**desired, "state": "complete"})
            old = state["events"].get(eid)
            if old is not None:
                if old["fill"] != value:
                    raise ValueError(f"seed differs from durable fill {eid}")
                if desired is not None:
                    if old["projection"] not in (None, desired):
                        raise ValueError(f"seed differs from durable projection {eid}")
                    old["projection"] = desired
            else:
                state["events"][eid] = {"fill": value, "observed_at": observed,
                                         "observed_run_id": self.run_id, "projection": desired,
                                         "feedback_pending": desired is None}
        if set(projections) - seen:
            raise ValueError("seed projection references an absent event")
        self._save(state)

    def close(self):
        if self._lock is not None:
            fcntl.flock(self._lock.fileno(), fcntl.LOCK_UN)
            self._lock.close()
            self._lock = None

    def __enter__(self):
        self._open()
        return self

    def __exit__(self, *args):
        self.close()
