"""Trajectory record schema — the ONE definition of what a harness logs, shared by both arms.

Trajectory writing is OBSERVABILITY: whether it runs changes no order, metric, or interaction. Both
arms import this module, so their records are interchangeable as SFT data.

A stdlib-only module: sinks expose `.append(dict)`, and orders expose OrderIntent attributes.
Two streams, both OpenAI-normalized: one WINDOW record per decision, one CALL record per LLM API
call (sinks in evaluation/runlog.py). Only the record SHAPE lives here.
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger(__name__)

# ── helpers ─────────────────────────────────────────────────────────────────────────────────


def now_iso() -> str:
    """A record's `ts` (UTC): when we logged it, distinct from `as_of`, the instant it is about."""
    return datetime.now(timezone.utc).isoformat()


def to_market_tz(dt, market_tz: str):
    """A datetime in the MARKET's local clock, never UTC; the input unchanged if the tz is bad."""
    if dt is None:
        return None
    try:
        return dt.astimezone(ZoneInfo(market_tz))
    except Exception:
        return dt


def as_of_iso(observation) -> str:
    """observation.as_of in the market's local tz — "" when absent, unconverted if the tz is bad."""
    dt = getattr(observation, "as_of", None)
    if dt is None:
        return ""
    tz = getattr(observation, "market_tz", None)
    try:
        if tz:
            dt = dt.astimezone(ZoneInfo(tz))
    except ZoneInfoNotFoundError:
        # An unknown tz name would otherwise put UTC timestamps in the trajectory under a
        # market-local label.
        log.warning("unknown market_tz %r; trajectory timestamps stay in UTC", tz)
        pass
    return dt.isoformat()


def provider_family(model: str) -> str:
    """Wire-format family from the litellm model id prefix; a bare name (no `/`) is OpenAI-shaped."""
    return model.split("/", 1)[0] if "/" in model else "openai"


def usage_from_response(resp) -> dict | None:
    """Token usage in one shape regardless of provider: litellm normalizes to OpenAI's
    prompt/completion/total, else Anthropic's input/output names. Cache counts — Anthropic reports
    written-vs-read, OpenAI only read hits, under prompt_tokens_details.cached_tokens."""
    u = getattr(resp, "usage", None)
    if u is None:
        return None
    prompt = getattr(u, "prompt_tokens", None)
    completion = getattr(u, "completion_tokens", None)
    if prompt is None and completion is None:
        prompt = getattr(u, "input_tokens", None)
        completion = getattr(u, "output_tokens", None)
    total = getattr(u, "total_tokens", None)
    if total is None and (prompt is not None or completion is not None):
        total = (prompt or 0) + (completion or 0)
    out = {"input_tokens": prompt, "output_tokens": completion, "total_tokens": total}
    cc = getattr(u, "cache_creation_input_tokens", None)
    cr = getattr(u, "cache_read_input_tokens", None)
    if cr is None:
        det = getattr(u, "prompt_tokens_details", None)
        cr = getattr(det, "cached_tokens", None) if det is not None else None
    if cc is not None or cr is not None:
        out["cache_creation_input_tokens"] = cc
        out["cache_read_input_tokens"] = cr
    return out


def add_usage(observed: dict, usage: dict) -> None:
    """Accumulate the model and tool calls recorded for one completed invocation."""
    if (not isinstance(usage, dict) or type(usage.get("llm_calls")) is not int
            or usage["llm_calls"] < 0 or not isinstance(usage.get("tools_used"), dict)
            or any(type(n) is not int or n < 0 for n in usage["tools_used"].values())):
        raise ValueError("invalid model or tool usage counters")
    tools_used = observed["tools_used"]
    for name, count in usage["tools_used"].items():
        tools_used[name] = tools_used.get(name, 0) + count
    observed["llm_calls"] += usage["llm_calls"]


def dump_order(o) -> dict:
    """An OrderIntent as a plain dict — duck-typed, so this module needs no import from core."""
    return {"symbol": o.symbol, "side": o.side.value, "qty": o.qty, "notional": o.notional,
            "order_type": o.order_type.value, "limit_price": o.limit_price,
            "time_in_force": o.time_in_force.value,
            "position_intent": o.position_intent.value if o.position_intent else None}


# ── pure record builders (`ts` stamped internally) ──────────────────────────────────────────


def completion_metadata(raw) -> dict:
    """Explicit invocation termination facts only; absent facts remain absent.

    This allowlist keeps arbitrary harness ``raw`` contents out of the public trace.
    In particular, false and None are meaningful values and must not be dropped.
    Records without these keys omit the termination fields.
    """
    if not isinstance(raw, dict):
        return {}
    return {key: raw[key] for key in ("completion_reason", "iteration_exhausted", "iterations",
                                     "last_finish_reason", "reflection_pending") if key in raw}


def window_record(*, tools, messages, run_id, turn, model, provider, mode, phase,
                  as_of, market_open, harness,
                  orders, rationale, n_tool_calls, session_date=None, intraday_seq=None,
                  completion=None, invocation_id=None) -> dict:
    """One window's full conversation: tool defs, messages (system → observation → assistant/tool
    turns → rationale), meta, orders.

    `turn` is the run-global scored-window counter. It overloads three
    meanings at day edges — a premarket window shares it with that day's first intraday, and a
    postmarket window with the next day's premarket — so it reads as ambiguous in a viewer. The
    display coordinate is (`session_date`, `phase`, `intraday_seq`): intraday_seq is 0-based and
    resets each trading day, and is None for pre/post windows (which do not trade). Records
    carry an invocation_id shared with their calls and scored trace, distinguishing retries
    after resume even when all window coordinates are identical."""
    rec = {
        "tools": tools,
        "messages": messages,
        "meta_info": {
            "run_id": run_id, "turn": turn, "ts": now_iso(),
            "provider": provider, "model": model, "mode": mode,
            "phase": phase, "session_date": session_date, "intraday_seq": intraday_seq,
            "as_of": as_of, "market_open": market_open,
            "harness": harness,
        },
        "outcome": {"orders": [dump_order(o) for o in orders], "rationale": rationale,
                    "n_tool_calls": n_tool_calls, **completion_metadata(completion)},
    }
    if invocation_id is not None:
        rec["meta_info"]["invocation_id"] = invocation_id
    return rec


def call_record(*, run_id, turn, it, model, provider, finish_reason, text, tool_calls, usage,
                n_input, reasoning=None, invocation_id=None, mode=None, phase=None,
                as_of=None, market_open=None, session_date=None, intraday_seq=None) -> dict:
    """The model's OUTPUT + metadata only — the history lives once, in the window record."""
    rec = {
        "run_id": run_id, "turn": turn, "iter": it, "ts": now_iso(),
        "provider": provider, "model": model,
        "finish_reason": finish_reason, "text": text or "",
        "tool_calls": tool_calls, "usage": usage, "n_input_messages": n_input,
    }
    if reasoning:
        rec["reasoning_content"] = reasoning
    coordinates = {"mode": mode, "phase": phase, "as_of": as_of, "market_open": market_open,
                   "session_date": session_date, "intraday_seq": intraday_seq}
    if invocation_id is not None:
        rec["invocation_id"] = invocation_id
    if invocation_id is not None or any(value is not None for value in coordinates.values()):
        rec.update(coordinates)
    return rec


# ── the recorder: the two sinks + the per-window call counter ───────────────────────────────


class TrajectoryRecorder:
    """Wraps the two append-only sinks a harness is handed. Not evaluation/recorder.py's `Recorder`,
    which writes the scoring trace under results/; this writes the SFT trajectory under outputs/. A
    None sink skips that stream, but `calls_this_window` still counts, so llm_calls stays true."""

    def __init__(self, conversation_log=None, llmcall_log=None) -> None:
        self._conv = conversation_log        # window-level SFT trajectory | None
        self._calls = llmcall_log            # per-LLM-call concise log | None
        self.calls_this_window = 0
        self.invocation_id: str | None = None
        self._window_context: dict = {}

    def reset_window(self, *, run_id=None, turn=None, mode=None, phase=None, as_of=None,
                     market_open=None, session_date=None, intraday_seq=None) -> None:
        """Begin a distinct attempt; optional coordinates also accompany every call record."""
        self.calls_this_window = 0
        self.invocation_id = str(uuid4())
        self._window_context = {"run_id": run_id, "turn": turn, "mode": mode, "phase": phase,
                                "as_of": as_of, "market_open": market_open,
                                "session_date": session_date, "intraday_seq": intraday_seq}

    def record_call(self, **fields) -> dict:
        """Append the concise line if the sink exists; returns it for the caller's log echo."""
        self.calls_this_window += 1
        fields = {**self._window_context, **fields}
        if self.invocation_id is not None:
            fields["invocation_id"] = self.invocation_id
        rec = call_record(**fields)
        if self._calls is not None:
            self._calls.append(rec)
        return rec

    def append_window(self, **fields) -> dict:
        fields = {**self._window_context, **fields}
        if self.invocation_id is not None:
            fields["invocation_id"] = self.invocation_id
        rec = window_record(**fields)
        if self._conv is not None:
            self._conv.append(rec)
        return rec
