"""Link recorded calls to the assistant message at their recorded invocation and position."""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
import json

from sortinostreet.evaluation.export_run import invocation_metadata_agree


_MISSING = object()


def _same(left, right):
    if left is _MISSING or right is _MISSING:
        return left is right
    return (json.dumps(left, ensure_ascii=True, sort_keys=True, allow_nan=False)
            == json.dumps(right, ensure_ascii=True, sort_keys=True, allow_nan=False))


def _identifier(value):
    return value if isinstance(value, str) and value.strip() else None


def _call_location(record):
    if not isinstance(record, dict):
        return None, None
    index = record.get("n_input_messages")
    return _identifier(record.get("invocation_id")), index if type(index) is int and index >= 0 else None


def _response_matches(record, message):
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return False
    if "text" not in record or not _same(record["text"], message.get("content", _MISSING)):
        return False
    # The call log records flat tool calls. Conversation messages use the API
    # tool structure. Argument strings must agree exactly, including whitespace.
    tools = record.get("tool_calls")
    if not isinstance(tools, list):
        return False
    nested = []
    for tool in tools:
        if not isinstance(tool, dict) or set(tool) != {"id", "name", "arguments"}:
            return False
        nested.append({"id": tool["id"], "type": "function",
                       "function": {"name": tool["name"], "arguments": tool["arguments"]}})
    return _same(nested, message.get("tool_calls", []))


def _annotate(result, key, value):
    # Preserve original fields whose names coincide with dataset annotations.
    if key in result and not _same(result[key], value):
        original_key = "recorded_" + key
        suffix = 1
        while original_key in result:
            suffix += 1
            original_key = f"recorded_{key}_{suffix}"
        result[original_key] = result[key]
    result[key] = value


def _flatten(wrapper):
    record = wrapper.get("record")
    result = deepcopy(record) if isinstance(record, dict) else {"original_record": deepcopy(record)}
    if "source" in wrapper:
        _annotate(result, "source", deepcopy(wrapper["source"]))
    extras = {key: deepcopy(value) for key, value in wrapper.items()
              if key not in ("record", "source", "reason", "candidate_attempt_ids")}
    if extras:
        _annotate(result, "source_metadata", extras)
    return result


def _matched_call(wrapper, index, message):
    result = _flatten(wrapper)
    del result["text"], result["tool_calls"]
    extra = {}
    for field in ("reasoning", "reasoning_content"):
        if field in result:
            value = result.pop(field)
            if not _same(value, message.get(field, _MISSING)):
                extra[field] = value
    if extra:
        _annotate(result, "response_extra", extra)
    if "iter" in result and "iteration" not in result:
        result["iteration"] = result.pop("iter")
    _annotate(result, "message_index", index)
    _annotate(result, "matched_by", "invocation_id")
    return result


def attach_calls(attempts: list[dict], calls: list[dict]) -> dict:
    """Attach calls with a unique invocation and message position. Preserve all other calls."""
    by_invocation = defaultdict(list)
    assistant_messages = 0
    for attempt in attempts:
        if not isinstance(attempt.setdefault("model_calls", []), list):
            raise ValueError("attempt.model_calls must be a list")
        invocation = _identifier(attempt["metadata"].get("invocation_id"))
        if invocation is not None:
            by_invocation[invocation].append(attempt)
        assistant_messages += sum(isinstance(message, dict) and message.get("role") == "assistant"
                                  for message in attempt["messages"])

    locations = [_call_location(wrapper.get("record")) for wrapper in calls]
    occurrences = Counter(location for wrapper, location in zip(calls, locations)
                          if "reason" not in wrapper)
    unmatched = []
    for wrapper, (invocation, index) in zip(calls, locations):
        record = wrapper.get("record")
        candidates = by_invocation.get(invocation, [])
        if "reason" in wrapper:
            # The raw archive has already ruled out a link, for example when
            # the linked conversation contradicts the run or window metadata.
            reason = deepcopy(wrapper["reason"])
        elif not isinstance(record, dict):
            reason = "invalid_call_record"
        elif invocation is None:
            reason = "missing_invocation_id"
        elif not candidates:
            reason = "no_completed_conversation_for_invocation"
        elif len(candidates) != 1:
            reason = "duplicate_invocation_id"
        elif not invocation_metadata_agree(record, candidates[0]["metadata"]):
            reason = "conflicting_invocation_metadata"
        elif index is None or index >= len(candidates[0]["messages"]):
            reason = "invalid_message_index"
        elif occurrences[(invocation, index)] > 1:
            reason = "duplicate_call_message_index"
        else:
            attempt = candidates[0]
            message = attempt["messages"][index]
            if _response_matches(record, message):
                attempt["model_calls"].append(_matched_call(wrapper, index, message))
                continue
            reason = "no_matching_assistant_output"

        result = _flatten(wrapper)
        candidate_ids = wrapper.get("candidate_attempt_ids", [a["attempt_id"] for a in candidates])
        _annotate(result, "candidate_attempt_ids", deepcopy(candidate_ids))
        _annotate(result, "unmatched_reason", reason)
        unmatched.append(result)

    matched = len(calls) - len(unmatched)
    return {"unmatched_calls": unmatched,
            "counts": {"total": len(calls), "matched": matched, "unmatched": len(unmatched),
                       "assistant_messages": assistant_messages, "matched_by": {"invocation_id": matched}}}
