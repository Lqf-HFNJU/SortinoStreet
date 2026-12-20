"""Represent rejected calls as text at the model API boundary, without repairing them.

The raw conversation remains the execution/audit record. Some model APIs emit malformed
function arguments but reject the very same arguments in subsequent native tool-call
history. Only a call already rejected by the strict local parser is represented as quoted
data for transport. Its original arguments and actual rejection are both preserved.
"""
from __future__ import annotations

from copy import deepcopy
import json

from sortinostreet.core.contracts import parse_tool_arguments


REJECTED_CALLS_PREFIX = (
    "Framework transport record — rejected tool calls (original values, not executed):\n"
)
REJECTED_RESULTS_PREFIX = (
    "Framework transport record — rejected tool-call results/data (original results):\n"
)


class ToolHistoryError(ValueError):
    """Rejected-call history cannot be paired safely; do not invent or send a result."""


def _append_text(message: dict, text: str) -> None:
    content = message.get("content")
    if content is None or content == "":
        message["content"] = text
    elif isinstance(content, str):
        message["content"] = content + "\n\n" + text
    elif isinstance(content, list):
        content.append({"type": "text", "text": text})
    else:
        raise ToolHistoryError("rejected tool-call assistant content is not text or blocks")


def messages_for_transport(messages: list) -> list:
    """Return an independent, idempotent wire history for either harness and API.

    A malformed call is converted only when its complete contiguous tool-result batch
    contains a matching ``malformed_arguments`` rejection. Valid calls/results remain
    native and retain their relative order. Rejected results follow all native results,
    so a user message never interrupts pending native calls. Explicit batch indices in
    the quoted records retain each rejected call/result's original position.

    This function neither changes parsing/execution nor alters the source conversation.
    Incomplete or ambiguous rejected batches raise rather than fabricate tool outcomes.
    """
    copied = deepcopy(messages)
    out = []
    i = 0
    while i < len(copied):
        message = copied[i]
        calls = (message.get("tool_calls") or []) if message.get("role") == "assistant" else []
        if not isinstance(calls, list):
            raise ToolHistoryError("tool-call history must contain a list of calls")
        invalid = []
        for call_index, call in enumerate(calls):
            if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                raise ToolHistoryError("tool-call history has no function object")
            function = call["function"]
            _, error = parse_tool_arguments(function.get("arguments"), function.get("name"))
            if error is not None:
                invalid.append(call_index)
        if not invalid:
            out.append(message)
            i += 1
            continue

        # Do not transform a partial batch, guess identities, or pair across another
        # assistant/user message. Both harnesses finish all local results before sending.
        j = i + 1
        while j < len(copied) and copied[j].get("role") == "tool":
            j += 1
        results = copied[i + 1:j]
        call_ids = [call.get("id") for call in calls]
        result_ids = [result.get("tool_call_id") for result in results]
        if (any(not isinstance(cid, str) or not cid for cid in call_ids)
                or len(set(call_ids)) != len(call_ids)
                or any(not isinstance(cid, str) or not cid for cid in result_ids)
                or len(set(result_ids)) != len(result_ids)
                or len(results) != len(calls) or set(result_ids) != set(call_ids)):
            raise ToolHistoryError("rejected tool-call batch has missing, duplicate or unpaired results")
        results_by_id = {result["tool_call_id"]: result for result in results}
        invalid_ids = {call_ids[index] for index in invalid}
        for call_index in invalid:
            call = calls[call_index]
            result = results_by_id[call["id"]]
            if result.get("name", call["function"].get("name")) != call["function"].get("name"):
                raise ToolHistoryError("rejected tool-call result names a different tool")
            try:
                rejection = json.loads(result.get("content"))
            except (TypeError, ValueError) as exc:
                raise ToolHistoryError("rejected tool-call result is not a recorded JSON rejection") from exc
            if not isinstance(rejection, dict) or rejection.get("reason") != "malformed_arguments":
                raise ToolHistoryError("malformed tool-call arguments have no matching rejection")

        rejected_calls = [{"call_index": index, "tool_call": calls[index]} for index in invalid]
        rejected_results = [{"result_index": index, "tool_result": result}
                            for index, result in enumerate(results)
                            if result["tool_call_id"] in invalid_ids]
        valid_calls = [call for call in calls if call["id"] not in invalid_ids]
        if valid_calls:
            message["tool_calls"] = valid_calls
        else:
            del message["tool_calls"]
        _append_text(message, REJECTED_CALLS_PREFIX + json.dumps(rejected_calls, ensure_ascii=False))
        out.append(message)
        out.extend(result for result in results if result["tool_call_id"] not in invalid_ids)
        out.append({"role": "user", "content": REJECTED_RESULTS_PREFIX
                    + json.dumps(rejected_results, ensure_ascii=False)})
        i = j
    return out
