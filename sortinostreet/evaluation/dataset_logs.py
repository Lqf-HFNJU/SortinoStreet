"""Preserve raw interaction logs that have no proven complete conversation.

Log fragments are evidence, not reconstructed model messages. Local log clocks
are never interpreted as UTC or used to invent precise call associations.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from datetime import datetime
import re


_HEADER = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}[,.]\d+)\s+"
    r"(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL)\s+([^:]+):\s?(.*)$")
_PHASE = re.compile(r"^═══\s+(PREMARKET|INTRADAY|POSTMARKET)\s+(-?\d+)\s+│\s+as_of=(.*?)\s+│")
_INPUT = re.compile(r"^win\s+(-?\d+)\s+│\s+input observation:\s*$")
_DONE = re.compile(r"^win\s+(-?\d+)\s+│\s+(DONE|TRUNCATED):")
_TRUNCATED = re.compile(r"…\(\+\d+ chars\)")


def _time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    return str(value) if value is not None else None


def _blocks(text):
    lines = text.splitlines(keepends=True)
    blocks = []
    current = None
    input_header = None

    def finish(stop):
        nonlocal current, input_header
        if current is not None:
            current["end"] = stop
            if input_header is not None:
                current["input_end"] = stop
            blocks.append(current)
        current, input_header = None, None

    for offset, line in enumerate(lines):
        header = _HEADER.match(line.rstrip("\r\n"))
        if header is None:
            continue
        if input_header is not None:
            current["input_end"] = offset
            input_header = None
        message = header[4]
        phase = _PHASE.match(message)
        observation = _INPUT.match(message)
        if phase:
            finish(offset)
            current = {"start": offset, "turn": int(phase[2]),
                       "phase": phase[1].lower(), "as_of": phase[3], "complete": False}
        elif observation:
            turn = int(observation[1])
            # A phase header immediately before the input belongs to this block.
            if current is None or current["turn"] != turn or "input_start" in current:
                finish(offset)
                current = {"start": offset, "turn": turn, "complete": False}
            current["input_start"] = offset + 1
            input_header = offset
        elif current is not None:
            completion = _DONE.match(message)
            if completion and int(completion[1]) == current["turn"]:
                current["complete"] = True
    finish(len(lines))
    for block in blocks:
        if "input_start" in block:
            value = "".join(lines[block["input_start"]:block.get("input_end", block["end"])])
            # Logging adds exactly one newline after the original user string.
            block["input"] = value[:-1] if value.endswith("\n") else value
    return lines, blocks


def extract_partial_interactions(archive) -> list:
    """Keep incomplete/ambiguous interaction blocks with exact text and lines.

    A normal block is omitted only when its end marker, window coordinate, and
    exact logged input agree with a saved conversation. If duplicate blocks
    outnumber matching conversations, all such blocks remain as raw evidence.
    """
    conversations = []
    for window in archive.get("windows", []):
        for attempt in window.get("attempts", []):
            record = attempt.get("record", {})
            metadata = record.get("meta_info", {})
            inputs = [message.get("content") for message in record.get("messages", [])
                      if isinstance(message, dict) and message.get("role") == "user"]
            conversations.append({"turn": metadata.get("turn"), "phase": metadata.get("phase"),
                                  "as_of": _time(metadata.get("as_of")),
                                  "input": inputs[0] if inputs else None})

    parsed = []
    complete_candidates = Counter()
    for log in archive.get("runtime_logs", []):
        text = log.get("text")
        if not isinstance(text, str):
            continue
        lines, blocks = _blocks(text)
        for block in blocks:
            matches = []
            if block["complete"] and "input" in block:
                for index, conversation in enumerate(conversations):
                    if conversation["turn"] != block["turn"] or conversation["input"] != block["input"]:
                        continue
                    if "phase" in block and conversation["phase"] != block["phase"]:
                        continue
                    if "as_of" in block and conversation["as_of"] != _time(block["as_of"]):
                        continue
                    matches.append(index)
            block["matches"] = tuple(matches)
            if matches:
                complete_candidates[tuple(matches)] += 1
        parsed.append((log, lines, blocks))

    result = []
    for log, lines, blocks in parsed:
        for block in blocks:
            matches = block["matches"]
            if matches and complete_candidates[matches] <= len(matches):
                continue
            start, end = block["start"], block["end"]
            original = "".join(lines[start:end])
            truncated = [index + 1 for index in range(start, end) if _TRUNCATED.search(lines[index])]
            reason = ("missing_completion_marker" if not block["complete"] else
                      "no_matching_saved_conversation" if not matches else
                      "ambiguous_repeated_interaction")
            fragment = {
                "partial_interaction_id": f"partial_log_{len(result) + 1:06d}",
                "source": {**deepcopy(log.get("source") or {}),
                           "line_start": start + 1, "line_end": end},
                "turn": block["turn"], "reason": reason,
                "text": original, "log_output_truncated": bool(truncated),
                "truncated_output_lines": truncated,
            }
            for field in ("phase", "as_of"):
                if field in block:
                    fragment[field] = block[field]
            result.append(fragment)
    return result
