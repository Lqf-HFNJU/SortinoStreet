"""Readable research dataset from saved run records, without value encoding.

Conversations are complete samples. Duplicate observational copies are removed
only when their content is already represented; distinct attempts remain distinct.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import re

from sortinostreet.evaluation.dataset_calls import attach_calls
from sortinostreet.evaluation.dataset_logs import extract_partial_interactions
from sortinostreet.evaluation.export_run import invocation_metadata_agree
from sortinostreet.evaluation.run_scoring import scored_paper_fills, validate_window_ledger
from sortinostreet.evaluation.trades import execution_counts, execution_ids


def _key(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _execution_key(record):
    return json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _clock(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo:
            return dt.timestamp()
    except (ValueError, TypeError, OverflowError):
        pass
    return str(value or "")


def _same_orders(left, right):
    """Trace omits time_in_force; every field it DID record must match exactly."""
    if not isinstance(left, list) or not isinstance(right, list) or len(left) != len(right):
        return False
    return all(isinstance(a, dict) and isinstance(b, dict)
               and all(k in b and _key(v) == _key(b[k]) for k, v in a.items())
               for a, b in zip(left, right))


_LOG_HEADER = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}[,.]\d+)\s+"
    r"(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL)\s+([^:]+):\s?(.*)$")
_LIFECYCLE = re.compile(
    r"^(?:RESUMING\b|resum(?:e|ing)\b|caught signal\b|checkpoint\b|"
    r"run\s+\S+\s+(?:completed|stopped|started)\b|shutdown\b|stopping\b)", re.I)


def _run_events(logs):
    events = []
    for log in logs:
        current = None
        prefix = []
        seen_header = False
        for number, line in enumerate(str(log.get("text") or "").splitlines(keepends=True), 1):
            match = _LOG_HEADER.match(line.rstrip("\r\n"))
            if match:
                if prefix:
                    events.append({"level": "UNPARSED", "message": "".join(prefix),
                                   "source": {**deepcopy(log.get("source") or {}), "line": 1}})
                    prefix.clear()
                seen_header = True
                keep = match[2] in {"WARNING", "WARN", "ERROR", "CRITICAL"} or bool(_LIFECYCLE.match(match[4]))
                current = None
                if keep:
                    current = {"timestamp": match[1], "level": match[2], "logger": match[3],
                               "message": match[4],
                               "source": {**deepcopy(log.get("source") or {}), "line": number}}
                    events.append(current)
            elif current is not None:
                # A traceback or other continuation remains attached to its event.
                current.setdefault("details", "")
                current["details"] += line
            elif not seen_header:
                prefix.append(line)
        if prefix:
            events.append({"level": "UNPARSED", "message": "".join(prefix),
                           "source": {**deepcopy(log.get("source") or {}), "line": 1}})
    return events


def _paper_execution_scoring(archive: dict) -> dict | None:
    """Describe the published paper activity set separately from account observations."""
    card = archive["run_card"]
    contract = _mapping(card.get("scoring"))
    artifacts = _mapping(archive.get("artifacts"))
    policy = contract.get("execution_policy")
    if policy != "owned_paper_orders" and not ({"paper_orders", "paper_executions"} & artifacts.keys()):
        return None
    state = {"status": "unpublished", "executions_through": None, "fills": None}
    if card.get("status") not in {"completed", "stopped"} or card.get("metrics") is None:
        return state

    try:
        if policy != "owned_paper_orders" or _mapping(card.get("config")).get("mode") != "paper":
            raise ValueError("paper execution evidence lacks its paper scoring contract")
        if card.get("run_id") != archive["run_id"]:
            raise ValueError("paper scoring run ID differs from the exported run")
        financial_files = {"run_card.json", "trace.jsonl", "audit_ledger.jsonl", "recovered_fills.jsonl",
                           "paper_orders.json", "paper_executions.json"}
        for item in archive.get("diagnostics", []):
            if (item.get("code") in {"missing_file", "invalid_record", "source_changed", "source_changed_after_read"}
                    and Path(_mapping(item.get("source")).get("path", "")).name in financial_files):
                raise ValueError(f"financial evidence incomplete or unstable: {item['source']['path']}")
        trace = [row["record"] for row in archive.get("scored_windows", [])]
        ledger = [row["record"] for row in artifacts["audit_ledger"]]
        recovered = [row["record"] for row in artifacts.get("recovered_fills", [])]
        validate_window_ledger(trace, ledger)
        book, snapshot = (artifacts[key]["record"] for key in ("paper_orders", "paper_executions"))
        scored = scored_paper_fills(card, trace, ledger, recovered, book, snapshot)
        trades = [fill for fill in scored if fill.get("side") in {"buy", "sell"}]
        counts = execution_counts(trades)
        if any(type(card["metrics"].get(k)) is not int or card["metrics"][k] != v for k, v in counts.items()):
            raise ValueError("verified execution counts differ from the published metrics")
        return {**state, "status": "published", "executions_through": contract["executions_through"],
                "fills": trades}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return {**state, "status": "unverified", "reason": str(exc)}


def build_dataset(archive: dict) -> dict:
    """Convert an archive to a dataset with complete readable conversations.

    Native tool-schema keys and message values are copied verbatim. The dataset
    is self-contained and retains every recorded attempt.
    """
    if not isinstance(archive, dict) or archive.get("format") != "sortinostreet.run_export":
        raise ValueError("build_dataset expects a sortinostreet.run_export object")
    if not isinstance(archive.get("run_id"), str) or not archive["run_id"].strip():
        raise ValueError("run archive requires a nonempty run_id")
    if not isinstance(archive.get("run_card"), dict):
        raise ValueError("run archive requires a run_card object")
    if not isinstance(archive.get("windows"), list):
        raise ValueError("run archive requires a windows array")
    for window in archive["windows"]:
        if (not isinstance(window, dict) or not isinstance(window.get("window_id"), str)
                or not window["window_id"].strip()
                or not isinstance(window.get("coordinate"), dict)
                or not isinstance(window.get("attempts"), list)):
            raise ValueError("archive windows require a window_id, coordinate object, and attempts array")
        for attempt in window["attempts"]:
            if (not isinstance(attempt, dict) or not isinstance(attempt.get("attempt_id"), str)
                    or not attempt["attempt_id"].strip() or not isinstance(attempt.get("record"), dict)):
                raise ValueError("archive attempts require an attempt_id and record object")
    for field in ("segments", "scored_windows", "unmatched_llm_calls", "runtime_logs", "sources", "diagnostics"):
        if field in archive and not isinstance(archive[field], list):
            raise ValueError(f"run archive {field} must be an array")
    run = deepcopy(archive["run_card"])
    run_id = archive["run_id"]
    if run.get("run_id") == run_id:
        run.pop("run_id", None)

    # Store each distinct tool definition once; same-name variants receive a suffix.
    tools, tool_keys = {}, {}

    def tool_names(definitions):
        names = []
        for definition in definitions:
            signature = _key(definition)
            if signature not in tool_keys:
                function = _mapping(_mapping(definition).get("function"))
                base = function.get("name") or _mapping(definition).get("name") or "unnamed_tool"
                base = str(base)
                name, version = base, 1
                while name in tools:
                    version += 1
                    name = f"{base}@{version}"
                tools[name] = deepcopy(definition)
                tool_keys[signature] = name
            names.append(tool_keys[signature])
        return names

    # Latest configuration stays directly readable in run.config. Only distinct
    # older configurations need their own named history entries.
    prior_configs = {}
    config_names = {_key(run["config"]): "run"} if "config" in run else {}

    def configuration_name(config):
        signature = _key(config)
        if signature not in config_names:
            name = f"previous_config_{len(prior_configs) + 1}"
            prior_configs[name] = deepcopy(config)
            config_names[signature] = name
        return config_names[signature]

    segments = []
    for wrapper in archive.get("segments", []):
        record = wrapper["record"]
        snapshot = _mapping(record.get("run_card"))
        segment = {k: deepcopy(v) for k, v in record.items()
                   if k not in {"run_id", "run_card", "previous_run_card"}}
        if "run_id" in record and record["run_id"] != run_id:
            segment["run_id"] = deepcopy(record["run_id"])
        if "config" in snapshot:
            segment["configuration_id"] = configuration_name(snapshot["config"])
        segment["source"] = deepcopy(wrapper.get("source"))
        # Preserve metadata that differs from the final run (model/harness/world)
        # without copying another entire run card into every resume event.
        changed = {k: deepcopy(v) for k, v in snapshot.items()
                   if k not in {"run_id", "segment_id", "config"}
                   and (k not in run or _key(v) != _key(run[k]))}
        for key, inherited in (("run_id", run_id), ("segment_id", segment.get("segment_id"))):
            if key in snapshot and _key(snapshot[key]) != _key(inherited):
                changed[key] = deepcopy(snapshot[key])
        if changed:
            segment["metadata"] = changed
        previous = _mapping(record.get("previous_run_card"))
        if previous:
            status_fields = {"status", "finished_at", "stopped_reason", "metrics", "observed", "terminal"}
            segment["previous_status"] = {k: deepcopy(v) for k, v in previous.items()
                                           if k in status_fields}
            if "config" in previous:
                segment["previous_configuration_id"] = configuration_name(previous["config"])
            previous_metadata = {k: deepcopy(v) for k, v in previous.items()
                                 if k not in status_fields | {"run_id", "segment_id", "config"}
                                 and (k not in snapshot and k not in run
                                      or _key(v) != _key(snapshot.get(k, run.get(k))))}
            for key, inherited in (("run_id", run_id), ("segment_id", record.get("previous_segment_id", previous.get("segment_id")))):
                if key in previous and _key(previous[key]) != _key(inherited):
                    previous_metadata[key] = deepcopy(previous[key])
            if previous_metadata:
                segment["previous_metadata"] = previous_metadata
            if previous.get("segment_id") is not None:
                segment.setdefault("previous_segment_id", previous["segment_id"])
        segments.append(segment)

    windows, attempts, calls = [], [], []
    by_invocation = defaultdict(list)
    for original in archive.get("windows", []):
        window = {"window_id": original["window_id"], **deepcopy(original["coordinate"]),
                  "attempts": [], "evaluations": []}
        for saved in original.get("attempts", []):
            record = saved["record"]
            meta = deepcopy(_mapping(record.get("meta_info")))
            for key in ("turn", "as_of", "phase", "session_date", "intraday_seq"):
                if key in meta and _key(meta[key]) == _key(window.get(key)):
                    meta.pop(key)
            messages = deepcopy(record.get("messages", []))
            decision = deepcopy(_mapping(record.get("outcome")))
            rationale = decision.get("rationale")
            final_index = None
            if isinstance(messages, list) and isinstance(rationale, str):
                for i in range(len(messages) - 1, -1, -1):
                    msg = _mapping(messages[i])
                    if msg.get("role") == "assistant":
                        if msg.get("content") == rationale:
                            final_index = i
                            decision.pop("rationale")
                        break
            attempt = {"attempt_id": saved["attempt_id"], "metadata": meta,
                       "available_tools": tool_names(record.get("tools", [])),
                       "messages": messages, "model_calls": [], "decision": decision,
                       "source": deepcopy(saved.get("source"))}
            if final_index is not None:
                attempt["final_message_index"] = final_index
            extra = {k: deepcopy(v) for k, v in record.items() if k not in {"meta_info", "tools", "messages", "outcome"}}
            if extra:
                attempt["additional_fields"] = extra
            window["attempts"].append(attempt)
            attempts.append(attempt)
            # Full coordinates are useful while matching calls, then kept once
            # at window level unless a particular attempt recorded a difference.
            for key in ("turn", "as_of", "phase", "session_date", "intraday_seq"):
                attempt["metadata"].setdefault(key, deepcopy(original["coordinate"].get(key)))
            attempt["metadata"].setdefault("run_id", run_id)
            invocation = meta.get("invocation_id")
            if isinstance(invocation, str) and invocation.strip():
                by_invocation[invocation].append((window, attempt))
            calls.extend(saved.get("llm_calls", []))
        windows.append(window)
    calls.extend(archive.get("unmatched_llm_calls", []))
    calls.sort(key=lambda r: (_clock(r["record"].get("ts")) if isinstance(_clock(r["record"].get("ts")), float) else float("inf"),
                             str(r.get("source", {}).get("path", "")), r.get("source", {}).get("line", 0)))
    call_result = attach_calls(attempts, calls)
    for window in windows:
        for attempt in window["attempts"]:
            meta = attempt["metadata"]
            # These facts already live on the run/window/attempt. Distinct values
            # remain on the call, including any model change within an attempt.
            for call in attempt["model_calls"]:
                for key, value in {"run_id": run_id, **window, **meta}.items():
                    if key in {"run_id", "turn", "model", "provider", "mode", "phase", "as_of",
                               "session_date", "intraday_seq", "invocation_id"}:
                        if key in call and _key(call[key]) == _key(value):
                            call.pop(key)
            if meta.get("run_id") == run_id:
                meta.pop("run_id", None)
            for key in ("turn", "as_of", "phase", "session_date", "intraday_seq"):
                if _key(meta.get(key)) == _key(window.get(key)):
                    meta.pop(key, None)

    unmatched_evaluations = []
    window_fill_keys = set()
    window_activity_ids = set()
    stripped_rationales = stripped_orders = 0
    for wrapper in archive.get("scored_windows", []):
        record = deepcopy(wrapper["record"])
        links = []
        window = None
        invocation = record.get("invocation_id")
        matches = by_invocation.get(invocation, []) if isinstance(invocation, str) else []
        if len(matches) == 1 and not wrapper.get("reason"):
            target, attempt = matches[0]
            link = {"attempt_id": attempt["attempt_id"], "match": "invocation_id"}
            metadata = {"run_id": run_id, **target, **attempt["metadata"]}
            if (wrapper.get("conversation_candidates") == [link]
                    and invocation_metadata_agree(record, metadata)):
                window = target
                links.append(link)
        if window is not None:
            rationale = record.get("rationale")
            if isinstance(rationale, str) and (
                    attempt["decision"].get("rationale") == rationale
                    or ("final_message_index" in attempt and
                        attempt["messages"][attempt["final_message_index"]].get("content") == rationale)):
                record.pop("rationale")
                stripped_rationales += 1
            if "orders" in record and _same_orders(record["orders"], attempt["decision"].get("orders")):
                record.pop("orders")
                stripped_orders += 1
            for key in ("turn", "as_of", "session_date"):
                if key in record and _key(record[key]) == _key(window.get(key)):
                    record.pop(key)
        result = {"evaluation_id": wrapper["trace_id"], **record,
                  "conversation_matches": links, "source": deepcopy(wrapper.get("source"))}
        fills = result.get("fills", [])
        _, activity_ids = execution_ids(fills, window_activity_ids)
        window_activity_ids.update(activity_ids)
        for fill in fills:
            if _mapping(fill).get("id"):
                window_fill_keys.add(_execution_key({"turn": wrapper["record"].get("turn"), **fill}))
        if window is not None:
            window["evaluations"].append(result)
        else:
            result["unmatched_reason"] = wrapper.get("reason") or "no_unique_invocation_match"
            unmatched_evaluations.append(result)

    # Canonical trace executions carry the completed-window context. Avoid a
    # second copy from the ledger/recovery stream, retaining unmatched records.
    events, event_keys, ledger_duplicates = [], {}, 0
    artifacts = _mapping(archive.get("artifacts"))
    for stream_name in ("audit_ledger", "recovered_fills"):
        for wrapper in artifacts.get(stream_name, []):
            record = deepcopy(wrapper["record"])
            execution_ids([record])
            signature = _execution_key(record)
            if signature in window_fill_keys:
                ledger_duplicates += 1
                continue
            identified = isinstance(record.get("id"), str) and bool(record["id"])
            if identified and signature in event_keys:
                events[event_keys[signature]]["sources"].append(deepcopy(wrapper.get("source")))
                ledger_duplicates += 1
                continue
            if identified:
                event_keys[signature] = len(events)
            events.append({**record, "sources": [deepcopy(wrapper.get("source"))]})

    limitations = [deepcopy(d) for d in archive.get("diagnostics", [])
                   if d.get("code") not in {"snapshot_scope", "unmatched_calls"}]
    for item in limitations:
        if item.get("code") == "recorded_material_only":
            item["message"] = ("Only recorded conversations and outcomes can be included. Overwritten "
                               "configurations and interactions not saved before a crash cannot be recovered; "
                               "separate paper run IDs remain separate datasets.")
    if call_result["unmatched_calls"]:
        limitations.append({"code": "unmatched_model_calls",
                            "message": "Responses without a unique corresponding saved assistant message are retained separately.",
                            "count": len(call_result["unmatched_calls"])})
    run_events = _run_events(archive.get("runtime_logs", []))
    partial_interactions = extract_partial_interactions(archive)
    if partial_interactions:
        limitations.append({"code": "partial_interactions",
                            "message": "Some interactions exist only as runtime log fragments; these are retained without inventing a complete conversation. Logged values may already be truncated.",
                            "count": len(partial_interactions)})
    statistics = {k: deepcopy(v) for k, v in archive.get("summary", {}).items()
                  if k not in {"status", "mode", "models", "unmatched_llm_calls"}}
    statistics["matched_model_calls"] = call_result["counts"].get("matched", 0)
    statistics["call_matching_methods"] = call_result["counts"].get("matched_by", {})
    statistics["assistant_messages"] = call_result["counts"].get("assistant_messages", 0)
    statistics["unmatched_model_calls"] = len(call_result["unmatched_calls"])
    statistics["partial_interactions"] = len(partial_interactions)
    paper_scoring = _paper_execution_scoring(archive)
    if paper_scoring is not None and paper_scoring["status"] == "unverified":
        limitations.append({"code": "unverified_paper_execution_scoring", "message": paper_scoring["reason"]})
    return {
        "format": "sortinostreet.run_dataset", "run_id": run_id,
        "run": run, "previous_configurations": prior_configs, "segments": segments,
        "tools": tools, "windows": windows,
        "unmatched_calls": call_result["unmatched_calls"],
        "partial_interactions": partial_interactions,
        "unmatched_evaluations": unmatched_evaluations,
        "execution_events": events, "run_events": run_events,
        **({"paper_execution_scoring": paper_scoring} if paper_scoring is not None else {}),
        "statistics": statistics, "limitations": limitations,
        "provenance": {
            "exported_at": archive.get("exported_at"), "sources": deepcopy(archive.get("sources", [])),
            "processing": {
                "messages": "All saved conversation messages, including system prompts, copied verbatim in original order.",
                "tools": "Full definitions stored by name once; available_tools preserves each attempt's ordered tool surface. Changed definitions use @2, @3 suffixes.",
                "model_calls": "One metadata row per saved response; duplicate response bodies omitted only when represented by the linked assistant message. Unique fields remain in response_extra.",
                "evaluation": "Recorded equity and observed executions. conversation_matches retain their original confidence. Duplicate rationale and orders may be read in the window's messages/decisions.",
                **({"paper_executions": "paper_execution_scoring.fills is the published, deduplicated activity set. Window fills and execution_events are account observations and may overlap that set."}
                   if paper_scoring is not None else {}),
                "runtime_logs": "Warning/error/critical and recognized lifecycle events retained with multiline details. Incomplete interaction fragments remain in partial_interactions; routine debug/info copies of saved conversations are omitted.",
                "omitted_operational_artifacts": ["checkpoint", "account_snapshots"],
                "removed_trace_rationale_copies": stripped_rationales,
                "removed_trace_order_copies": stripped_orders,
                "removed_ledger_execution_copies": ledger_duplicates,
            },
        },
    }
