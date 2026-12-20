"""Read-only export of a run's recorded interactions, including resume attempts.

No runtime/model/data-loader imports: exporting never starts a benchmark. The CLI
produces a readable dataset with full conversations and one copy of each tool
definition. The internal collector preserves source records under ``record``;
that archival layout remains available with --archive.
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Sequence

from sortinostreet.__about__ import APP_NAME


def _reject_constant(value):
    raise ValueError(f"non-finite JSON number: {value}")


def _timestamp(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        # A naive timestamp has no known timezone; do not invent one.
        return dt.timestamp() if dt.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def _time_key(value):
    stamp = _timestamp(value)
    return stamp if stamp is not None else str(value or "")


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _identifier(value):
    return value if isinstance(value, str) and value.strip() else None


def _join_key(value):
    # Even a syntactically valid but malformed coordinate must remain exportable.
    return json.dumps(value, sort_keys=True, ensure_ascii=True)


def invocation_metadata_agree(record, metadata):
    """Require the same invocation ID and agreement on every shared, known coordinate."""
    invocation = _identifier(record.get("invocation_id"))
    if invocation is None or invocation != metadata.get("invocation_id"):
        return False
    for key in ("run_id", "model", "provider", "mode", "turn", "phase", "as_of",
                "session_date", "intraday_seq", "market_open"):
        left, right = record.get(key), metadata.get(key)
        if left is not None and right is not None:
            compare = _time_key if key == "as_of" else _join_key
            if compare(left) != compare(right):
                return False
    return True


class _Reader:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.sources = []
        self.diagnostics = []
        self._read_states = []

    def source(self, path: Path, line=None):
        try:
            name = str(path.resolve().relative_to(self.root))
        except ValueError:
            name = str(path.resolve())
        return {"path": name, **({"line": line} if line is not None else {})}

    def note(self, code, message, **details):
        self.diagnostics.append({"code": code, "message": message, **details})

    def _bad(self, path, raw, exc, line=None):
        details = {"source": self.source(path, line),
                   "raw": raw.decode("utf-8", errors="replace")}
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            details["raw_base64"] = base64.b64encode(raw).decode("ascii")
        self.note("invalid_record", str(exc), **details)

    def _register(self, path, before, size, count):
        after = path.stat()
        stable = ((before.st_size, before.st_mtime_ns, before.st_ino)
                  == (after.st_size, after.st_mtime_ns, after.st_ino))
        self.sources.append({**self.source(path), "bytes_read": size,
                             "records": count,
                             "stable_during_read": stable})
        self._read_states.append((path, after, self.sources[-1]))
        if not stable:
            self.note("source_changed", "File changed while being read; export is a partial snapshot.",
                      source=self.source(path))

    def finish(self):
        # A file can change after its own read while larger streams are collected.
        for path, before, source in self._read_states:
            try:
                after = path.stat()
                stable = ((before.st_size, before.st_mtime_ns, before.st_ino)
                          == (after.st_size, after.st_mtime_ns, after.st_ino))
            except OSError:
                stable = False
            source["stable_until_export_end"] = stable
            if not stable:
                self.note("source_changed_after_read",
                          "File changed after it was read; artifacts may describe different moments.",
                          source=self.source(path))

    def json(self, path: Path, required=False):
        if not path.is_file():
            if required:
                self.note("missing_file", "Expected run artifact is missing.", source=self.source(path))
            return None
        before = path.stat()
        raw = path.read_bytes()
        result = None
        try:
            value = json.loads(raw, parse_constant=_reject_constant)
            if not isinstance(value, dict):
                raise ValueError("expected a JSON object")
            result = {"source": self.source(path), "record": value}
        except (ValueError, UnicodeDecodeError) as exc:
            self._bad(path, raw, exc)
        self._register(path, before, len(raw), int(result is not None))
        return result

    def jsonl(self, path: Path, required=False):
        if not path.is_file():
            if required:
                self.note("missing_file", "Expected run artifact is missing.", source=self.source(path))
            return []
        before = path.stat()
        rows, size = [], 0
        with path.open("rb") as stream:
            for line, raw in enumerate(stream, 1):
                size += len(raw)
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw, parse_constant=_reject_constant)
                    if not isinstance(record, dict):
                        raise ValueError("expected a JSON object")
                    rows.append({"source": self.source(path, line), "record": record})
                except (ValueError, UnicodeDecodeError) as exc:
                    self._bad(path, raw, exc, line)
        self._register(path, before, size, len(rows))
        return rows

    def text(self, path: Path):
        before = path.stat()
        raw = path.read_bytes()
        self._register(path, before, len(raw), None)
        result = {"source": self.source(path), "text": raw.decode("utf-8", errors="replace")}
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            result["raw_base64"] = base64.b64encode(raw).decode("ascii")
            self.note("invalid_log_encoding", "Original log bytes preserved as base64.",
                      source=self.source(path))
        return result


def _matching_files(directories, run_id, extension):
    """Collect SortinoStreet logs for every model involved in this run."""
    found = set()
    for directory in directories:
        if directory.is_dir():
            for path in directory.iterdir():
                if (path.name.startswith(f"{APP_NAME}_") and path.name.endswith(f"_{run_id}{extension}")
                        and path.is_file()):
                    found.add(path.resolve())
    return sorted(found)


def _for_run(rows, run_id, reader):
    kept = []
    for row in rows:
        record = row["record"]
        meta = record.get("meta_info")
        meta = meta if isinstance(meta, dict) else record
        recorded_id = meta.get("run_id")
        if recorded_id and recorded_id != run_id:
            reader.note("different_run_id", "Record excluded: its run_id differs from the requested run.",
                        **row)
        else:
            kept.append(row)
            if not recorded_id:
                reader.note("missing_run_id", "Run membership inferred from the filename only.",
                            source=row["source"])
    return kept


def _meta(attempt):
    value = attempt["record"].get("meta_info")
    return value if isinstance(value, dict) else {}


def _coordinate(meta):
    return {key: meta.get(key) for key in
            ("turn", "as_of", "phase", "session_date", "intraday_seq")}


def _invocation_attempt(record, by_invocation):
    invocation = _identifier(record.get("invocation_id"))
    if invocation is None:
        return None, "missing_invocation_id"
    candidates = by_invocation.get(invocation, [])
    if not candidates:
        return None, "no_completed_conversation_for_invocation"
    if len(candidates) > 1:
        return None, "duplicate_invocation_id"
    attempt = candidates[0]
    if not invocation_metadata_agree(record, _meta(attempt)):
        return None, "conflicting_invocation_metadata"
    return attempt, None


def build_export(run_dir: Path, *, repo_root: Path,
                 outputs_roots: Sequence[Path] | None = None,
                 logs_roots: Sequence[Path] | None = None) -> dict:
    """Collect all saved material for one run ID, preserving every attempt.

    Calls and scored traces link to a conversation only through a unique,
    consistent invocation ID. Unassigned records retain their source and reason.
    """
    root, directory = Path(repo_root).resolve(), Path(run_dir).resolve()
    if not directory.is_dir():
        raise ValueError(f"Run directory does not exist: {directory}")
    reader = _Reader(root)
    card_row = reader.json(directory / "run_card.json", required=True)
    card = card_row["record"] if card_row else {}
    if _mapping(card.get("app")).get("name") != APP_NAME:
        raise ValueError("Expected a SortinoStreet run_card.json")
    run_id = card.get("run_id")
    if not isinstance(run_id, str) or not run_id or Path(run_id).name != run_id:
        raise ValueError("run_id must be a nonempty filename component")
    output_dirs = [Path(p).resolve() for p in (outputs_roots or [root / "outputs"])]
    log_dirs = [Path(p).resolve() for p in (logs_roots or [root / "logs"])]

    segments = _for_run(reader.jsonl(directory / "run_segments.jsonl"), run_id, reader)
    if not segments:
        reader.note("config_history_unavailable",
                    "No segment journal exists. run_card contains only the last saved configuration; "
                    "previous overwritten configurations and resume boundaries cannot be reconstructed.")
    elif (segments[0]["record"].get("event") != "start"
          or any(not s["record"].get("history_complete", False) for s in segments)):
        reader.note("config_history_incomplete",
                    "Segment journal begins after the original start or explicitly reports incomplete history.")
    if not _mapping(card.get("config")):
        reader.note("config_unavailable", "The run card does not contain a resolved configuration.")
    if card.get("status") == "running":
        reader.note("run_not_finalized", "The card says running; this export does not prove the process is alive.")

    conversation_files = _matching_files([p / "conversations" for p in output_dirs], run_id, ".jsonl")
    call_files = _matching_files([p / "llm_calls" for p in output_dirs], run_id, ".jsonl")
    conversations, calls = [], []
    for path in conversation_files:
        conversations.extend(_for_run(reader.jsonl(path), run_id, reader))
    for path in call_files:
        calls.extend(_for_run(reader.jsonl(path), run_id, reader))
    if not conversations:
        reader.note("conversations_unavailable", "No complete window conversation records found.")
    if not calls:
        reader.note("llm_calls_unavailable", "No individual model response records found.")

    # Stored timestamps order attempts across model shards. No timestamp means the
    # source file/line order is all we have; this is explicitly noted below.
    def attempt_sort(row):
        stamp = _timestamp(_meta(row).get("ts"))
        return (stamp is None, stamp or 0, row["source"]["path"], row["source"]["line"])

    conversations.sort(key=attempt_sort)
    windows, groups, attempts, by_invocation = [], {}, [], defaultdict(list)
    for i, row in enumerate(conversations, 1):
        meta = _meta(row)
        coord = _coordinate(meta)
        # Without a time coordinate, do not pretend equal turn/phase means the same window.
        key = (_join_key(meta.get("turn")), _time_key(meta.get("as_of")), _join_key(meta.get("phase")))
        if not _identifier(meta.get("as_of")):
            key = (*key, i)
            reader.note("missing_window_time", "Window time is absent or invalid; kept as a separate window.",
                        source=row["source"])
        if key not in groups:
            groups[key] = {"window_id": f"window_{len(windows) + 1:06d}",
                           "coordinate": coord, "attempts": []}
            windows.append(groups[key])
        attempt = {"attempt_id": f"attempt_{i:06d}", **row,
                   "llm_calls": [], "trace_links": []}
        groups[key]["attempts"].append(attempt)
        attempts.append(attempt)
        if _identifier(meta.get("invocation_id")):
            by_invocation[meta["invocation_id"]].append(attempt)
    if any(_timestamp(_meta(a).get("ts")) is None for a in attempts):
        reader.note("attempt_order_incomplete", "Some attempts lack an absolute timestamp; source order is retained.")
    duplicated_ids = [key for key, values in by_invocation.items() if len(values) > 1]
    if duplicated_ids:
        reader.note("duplicate_invocation_ids", "Multiple saved conversations have the same invocation ID.",
                    invocation_ids=duplicated_ids)
    missing_ids = sum(_identifier(_meta(a).get("invocation_id")) is None for a in attempts)
    if missing_ids:
        reader.note("missing_conversation_invocation_ids", "Saved conversations lack an invocation ID.",
                    count=missing_ids)

    scored = reader.jsonl(directory / "trace.jsonl", required=True)
    scored_id_counts = Counter(_identifier(row["record"].get("invocation_id")) for row in scored)
    unlinked_traces = Counter()
    for i, row in enumerate(scored, 1):
        record = row["record"]
        row.update(trace_id=f"trace_{i:06d}", conversation_candidates=[])
        invocation = _identifier(record.get("invocation_id"))
        if invocation is not None and scored_id_counts[invocation] > 1:
            attempt, reason = None, "duplicate_scored_invocation_id"
        else:
            attempt, reason = _invocation_attempt(record, by_invocation)
        if reason:
            row["reason"] = reason
            unlinked_traces[reason] += 1
            continue
        row["conversation_candidates"].append({"attempt_id": attempt["attempt_id"], "match": "invocation_id"})
        attempt["trace_links"].append({"trace_id": row["trace_id"], "match": "invocation_id"})
    if unlinked_traces:
        reader.note("trace_without_conversation", "Scored windows retained without a conversation link.",
                    count=sum(unlinked_traces.values()), reasons=dict(unlinked_traces))

    unmatched = []
    for row in calls:
        attempt, reason = _invocation_attempt(row["record"], by_invocation)
        if reason:
            unmatched.append({**row, "reason": reason})
        else:
            attempt["llm_calls"].append(row)
    if unmatched:
        reader.note("unmatched_calls",
                    "Response records without an unambiguous completed invocation are preserved separately. "
                    "Call logs alone do not contain full request histories or missing tool results.",
                    count=len(unmatched))
    for a in attempts:
        a["llm_calls"].sort(key=lambda r: (type(r["record"].get("iter")) is not int,
                                         r["record"].get("iter") if type(r["record"].get("iter")) is int else 0,
                                         r["source"]["path"], r["source"]["line"]))

    snapshots = [reader.json(p) for p in sorted((directory / "account_snapshots").glob("*.json"))]
    snapshots = [s for s in snapshots if s is not None]
    artifacts = {
        "audit_ledger": reader.jsonl(directory / "audit_ledger.jsonl", required=True),
        "recovered_fills": reader.jsonl(directory / "recovered_fills.jsonl"),
        "checkpoint": reader.json(directory / "checkpoint.json"),
        "account_snapshots": snapshots,
    }
    for name in ("paper_progress", "paper_orders", "paper_executions"):
        path = directory / f"{name}.json"
        if path.is_file():
            artifacts[name] = reader.json(path)
    traces_by_coordinate = defaultdict(list)
    for row in scored:
        traces_by_coordinate[(_join_key(row["record"].get("turn")), _time_key(row["record"].get("as_of")))].append(row["trace_id"])
    for snapshot in snapshots:
        record = snapshot["record"]
        snapshot["candidate_trace_ids"] = traces_by_coordinate.get(
            (_join_key(record.get("turn")), _time_key(record.get("as_of"))), [])
    runtime_logs = [reader.text(p) for p in _matching_files(log_dirs, run_id, ".log")]
    if not runtime_logs:
        reader.note("runtime_logs_unavailable", "No text run logs found; error/retry details may be unavailable.")

    models = set()
    for candidate in [card, *(s["record"].get("run_card", {}) for s in segments)]:
        if isinstance(candidate, dict):
            model = _mapping(candidate.get("llm")).get("model")
            if _identifier(model):
                models.add(model)
    models.update(_meta(a)["model"] for a in attempts if _identifier(_meta(a).get("model")))
    models.update(c["record"]["model"] for c in calls if _identifier(c["record"].get("model")))
    usage, usage_records = Counter(), 0
    for call in calls:
        recorded_usage = call["record"].get("usage")
        if isinstance(recorded_usage, dict):
            usage_records += 1
            for key, value in recorded_usage.items():
                if type(value) in (int, float):
                    usage[key] += value
    repeated = sum(len(w["attempts"]) > 1 for w in windows)
    if repeated:
        reader.note("repeated_window_attempts",
                    "Repeated coordinates retained as separate attempts; repetition alone does not prove a resume.",
                    count=repeated)
    if snapshots:
        reader.note("snapshot_scope",
                    "Account snapshots are saved observations and may include stale resume tails. "
                    "Candidate trace links do not certify that a snapshot is the post-trade account.")
    reader.note("recorded_material_only",
                "This export preserves saved records. It cannot recover overwritten configurations, "
                "truncated traces, or interactions never flushed before a crash. Separate paper run IDs "
                "are not automatically treated as one resumed run.")
    reader.finish()
    return {
        "format": "sortinostreet.run_export",
        "run_id": run_id,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "status": card.get("status"), "mode": _mapping(card.get("config")).get("mode"),
            "models": sorted(models), "windows": len(windows), "conversation_attempts": len(attempts),
            "repeated_windows": repeated, "scored_windows": len(scored), "llm_calls": len(calls),
            "unmatched_llm_calls": len(unmatched), "segments_recorded": len(segments),
            "resume_events_recorded": sum(s["record"].get("event") == "resume" for s in segments),
            "resume_reported_by_card": bool(card.get("resumed")),
            "phase_counts": dict(Counter(_identifier(_meta(a).get("phase")) or "unknown" for a in attempts)),
            "recorded_usage": dict(usage), "calls_with_usage": usage_records,
            "usage_scope": "All saved call rows including retries/replayed attempts; not billable-cost verification.",
            "trace_scope": "Current saved trace, potentially ahead of the last durable checkpoint.",
        },
        "run_card": card,
        "segments": segments,
        "windows": windows,
        "scored_windows": scored,
        "unmatched_llm_calls": unmatched,
        "artifacts": artifacts,
        "runtime_logs": runtime_logs,
        "sources": reader.sources,
        "diagnostics": reader.diagnostics,
    }


def _check_destination(path, *, protected_dirs, sources, force):
    path = path.resolve()
    if any(path == p or p in path.parents for p in protected_dirs) or path in sources:
        raise ValueError(f"Refusing to write over source records or inside a source directory: {path}")
    if any((p / "run_card.json").is_file() or (p / "trace.jsonl").is_file() for p in path.parents):
        raise ValueError(f"Refusing to write inside another run's source directory: {path}")
    if path.exists() and not force:
        raise ValueError(f"Output already exists (use --force to replace): {path}")
    if path.exists() and not path.is_file():
        raise ValueError(f"Output is not a regular file: {path}")


def _atomic_write(destination, writer, *, force):
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    os.close(fd)
    pending = Path(name)
    try:
        writer(pending)
        if force:
            os.replace(pending, destination)
        else:
            # Hard-link publication fails if another exporter created the same target.
            os.link(pending, destination)
    finally:
        pending.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", help="Run ID under results/, or path to a run directory")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="Root containing results/, outputs/, logs/")
    parser.add_argument("--outputs-root", type=Path, action="append", help="Root containing conversations/ and llm_calls/; repeatable")
    parser.add_argument("--logs-root", type=Path, action="append", help="Root containing text .log files; repeatable")
    parser.add_argument("-o", "--output", type=Path, help="Destination JSON (default: exports/<run_id>.json)")
    parser.add_argument("--html", type=Path, help="Also write a self-contained offline HTML reader")
    parser.add_argument("--archive", action="store_true",
                        help="Write the full archival layout, including raw logs and checkpoints")
    layout = parser.add_mutually_exclusive_group()
    layout.add_argument("--pretty", dest="pretty", action="store_true", default=True,
                        help="Indent JSON for manual reading (default)")
    layout.add_argument("--minify", dest="pretty", action="store_false", help="Omit JSON indentation")
    parser.add_argument("--force", action="store_true", help="Replace existing exports; never source records")
    args = parser.parse_args(argv)
    root = args.repo_root.resolve()
    run = Path(args.run)
    if not run.is_absolute():
        candidate = root / run
        run = candidate if candidate.is_dir() else root / "results" / run
    run = run.resolve()
    outputs = [p.resolve() for p in (args.outputs_root or [root / "outputs"])]
    logs = [p.resolve() for p in (args.logs_root or [root / "logs"])]
    try:
        payload = build_export(run, repo_root=root, outputs_roots=outputs, logs_roots=logs)
        destination = (args.output or root / "exports" / f"{payload['run_id']}.json").resolve()
        html = args.html.resolve() if args.html else None
        if html == destination:
            raise ValueError("JSON and HTML destinations must differ")
        sources = {Path(s["path"]) if Path(s["path"]).is_absolute() else root / s["path"]
                   for s in payload["sources"]}
        for target in [destination, *([html] if html else [])]:
            _check_destination(target, protected_dirs=[root / "results", run, *outputs, *logs],
                               sources=sources, force=args.force)

        if args.archive:
            stored_payload = payload
        else:
            from sortinostreet.evaluation.run_dataset import build_dataset
            stored_payload = build_dataset(payload)

        def write_json(path):
            with path.open("w", encoding="utf-8", errors="backslashreplace") as stream:
                json.dump(stored_payload, stream, ensure_ascii=False, allow_nan=False,
                          indent=2 if args.pretty else None,
                          separators=None if args.pretty else (",", ":"))
                stream.write("\n")

        _atomic_write(destination, write_json, force=args.force)
        if html:
            from sortinostreet.evaluation.run_viewer import write_html
            _atomic_write(html, lambda p: write_html(stored_payload, p), force=args.force)
        print(json.dumps({"output": str(destination), "html": str(html) if html else None,
                          "format": stored_payload["format"],
                          "bytes": destination.stat().st_size,
                          "summary": stored_payload.get("statistics", payload["summary"]),
                          "diagnostics": len(stored_payload.get("limitations", payload["diagnostics"]))},
                         ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, TypeError) as exc:
        print(f"Export failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
