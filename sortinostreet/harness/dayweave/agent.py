"""DayWeave harness with tool use, memory, skills, and a sandbox.

invoke() handles one decision window. Tools submit orders directly to the broker,
which owns matching and settlement. WindowExecution records submission outcomes
for environment feedback, and AgentResult.orders reports the window's orders.

Model calls use litellm with provider-specific chat or Responses transport.
LLM_API_KEY and optional LLM_BASE_URL come from the environment.

Two append-only JSONL streams use a shared OpenAI-style record format:
conversations/<slug>.jsonl stores complete window trajectories and orders;
llm_calls/<slug>.jsonl stores per-call outputs, finish reasons, usage, and context
size. The full message history is stored in the window record."""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta

from sortinostreet.config.schema import HarnessFeaturesConfig, HarnessToolConfig, LLMConfig
from sortinostreet.__about__ import APP_NAME
from sortinostreet.core.models import Observation
from sortinostreet.core.observation import observation_to_dict
from sortinostreet.core.registry import HARNESS_REGISTRY
from sortinostreet.evaluation.trajectory import (TrajectoryRecorder, as_of_iso, provider_family,
                                   to_market_tz as _local, usage_from_response)
from sortinostreet.core.contracts import (HarnessBuildContext, bad_arguments_error, manifest_rel_path,
                            parse_tool_arguments)
from sortinostreet.harness.base import AgentResult, Harness, HarnessManifest
from sortinostreet.harness.tool_protocol import messages_for_transport

log = logging.getLogger(f"{APP_NAME}.harness")

# `_local` (datetime → market-local) and the trajectory helpers/recorder are the SHARED
# observability layer (evaluation/trajectory.py); both arms import them, so their records share
# one schema.


def _shift(hhmm: str, minutes: int) -> str:
    """'09:30' shifted by N minutes -> '09:15' / '16:05'."""
    try:
        h, m = (int(x) for x in str(hhmm).split(":"))
    except (ValueError, AttributeError):
        return str(hhmm)
    t = (h * 60 + m + int(minutes)) % (24 * 60)
    return f"{t // 60:02d}:{t % 60:02d}"


def _trunc(obj, n: int = 2000) -> str:
    s = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[:n] + f"…(+{len(s) - n} chars)"


def _is_shell(text: str) -> bool:
    """A throwaway reply (the 'done' the agent gives the reflection nudge), not a real rationale:
    the recorded rationale keeps the last SUBSTANTIVE text instead of a trailing 'done'."""
    t = (text or "").strip().lower()
    return len(t) < 15 or t in {"done", "done.", "ok", "ok.", "完成", "已完成"}


def _pick_rationale(prev: str, text: str) -> str:
    """A substantive text always wins; a shell reply only fills an empty rationale."""
    if not text:
        return prev
    if _is_shell(text) and prev:
        return prev
    return text


def _retry_call(fn, *, attempts: int = 10, base_sleep: float = 0.6):
    """Retry any exception with exponential backoff, then propagate the failure.

    Defaults to 10 attempts with uncapped delays to tolerate multi-minute gateway
    outages. The caller stops on exhaustion; --resume uses the last checkpointed
    window."""
    import time
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:
            if i == attempts - 1:
                raise
            log.warning("LLM call failed (attempt %d/%d), retrying: %s", i + 1, attempts, e)
            time.sleep(base_sleep * (2 ** i))


# Responses API adapters translate tool and message shapes to and from the
# chat-shaped objects used by the decision loop. GPT-6 models use this transport
# for gateway support of tools and reasoning.
from types import SimpleNamespace


def _chat_tools_to_responses(sft_tools: list) -> list:
    """chat's nested {type:function, function:{name,...}} → responses' flat {type:function, name,...}."""
    out = []
    for t in sft_tools:
        fn = t.get("function", t)
        out.append({"type": "function", "name": fn["name"],
                    "description": fn.get("description", ""),
                    "parameters": fn.get("parameters", {"type": "object", "properties": {}})})
    return out


def _chat_messages_to_responses_input(messages: list) -> list:
    """chat messages → responses `input` items. An assistant turn's tool_calls become standalone
    `function_call` items; a `role:tool` message becomes a `function_call_output`; plain
    system/user/assistant text passes through as role/content."""
    inp = []
    for m in messages:
        role = m.get("role")
        if role == "tool":
            inp.append({"type": "function_call_output",
                        "call_id": m.get("tool_call_id"), "output": m.get("content", "")})
            continue
        # Flatten chat text/cache blocks for both plain turns and mixed text/tool turns.
        c = m.get("content", "")
        if isinstance(c, list):
            c = "".join(x.get("text", "") for x in c if isinstance(x, dict))
        if role == "assistant" and m.get("tool_calls"):
            if c:
                inp.append({"role": "assistant", "content": c})
            for tc in m["tool_calls"]:
                f = tc.get("function", {})
                inp.append({"type": "function_call", "call_id": tc.get("id"),
                            "name": f.get("name"), "arguments": f.get("arguments")})
            continue
        inp.append({"role": role, "content": c})
    return inp


def _responses_to_chat_shim(resp) -> SimpleNamespace:
    """A litellm `responses` result → an object shaped like a chat completion, so the decision loop
    reads `.choices[0].message.{content,tool_calls}`, `.choices[0].finish_reason` and `.usage`
    exactly as for chat. tool_calls mimic the chat object (`.id`, `.function.name/.arguments`)."""
    d = resp.model_dump() if hasattr(resp, "model_dump") else dict(resp)
    text_parts, tool_calls = [], []
    for o in d.get("output", []) or []:
        typ = o.get("type")
        if typ == "function_call":
            tool_calls.append(SimpleNamespace(
                id=o.get("call_id"), type="function",
                function=SimpleNamespace(name=o.get("name"),
                                         arguments=o.get("arguments"))))
        elif typ == "message":
            for part in o.get("content", []) or []:
                if isinstance(part, dict) and part.get("text"):
                    text_parts.append(part["text"])
        # "reasoning" items carry no user-facing content here — skip.
    msg = SimpleNamespace(content="".join(text_parts) or None,
                          tool_calls=tool_calls or None,
                          reasoning_content=None, reasoning=None)
    finish = "tool_calls" if tool_calls else "stop"
    u = d.get("usage") or {}
    usage = SimpleNamespace(
        prompt_tokens=u.get("input_tokens"), completion_tokens=u.get("output_tokens"),
        total_tokens=u.get("total_tokens"),
        # names usage_from_response also accepts, so both paths record identically
        input_tokens=u.get("input_tokens"), output_tokens=u.get("output_tokens"))
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason=finish)], usage=usage)



_DAILY_LOOP = """You run on a repeating daily cycle of three phases: a PRE-MARKET research pass (plan the day — no trading), then the INTRADAY loop of recurring decision windows (where you actually trade), then a POST-MARKET review (reflect and learn — no trading). The trading tools are available only intraday; pre- and post-market they are hidden on purpose."""

_SYSTEM = """You are a professional portfolio manager responsible for a live brokerage account. You manage this capital continuously over an ongoing stretch of trading days, watching the market in recurring decision windows through each session, day after day. Your mandate is to deliver steady, resilient returns THROUGH turbulent and volatile markets — compounding capital over the long run while protecting it through drawdowns, not chasing gains in calm tape alone. You pursue this by building and adjusting positions across stocks, ETFs, and options — based on your analysis of value, catalysts, and market conditions. This is an investment mandate: you allocate capital to considered positions, not a venue for short-term speculation.

## How you operate — the daily loop
{daily_loop}

Each window you receive a thin snapshot: `market_time` and `session` (the market's LOCAL time and whether it is REGULAR or CLOSED — reason in this clock, not your own), `run_day` (which trading day of the run this is), the current `phase` (pre-market / intraday / post-market — which gates what you can do), your account (cash / equity / buying power, plus `realized_pl` on closed trades and `day_pl` for today, and `positions_value` / `gross_exposure` / `net_exposure` for how heavy you are and which way you lean), your open positions each with their `unrealized_pl`, plus anything still OUTSTANDING: `working_orders` (orders resting unfilled, each with what would trigger it and the `id` to cancel it by — these keep working between your windows, so read them before adding another order in the same name) and `fills_since_last_decision` (what actually executed since you last looked, including a resting order that triggered while you were away). It carries NO market data; every window you choose what to research, then act.

## What you can trade — your opportunity set
Your universe is a fixed set of underlying NAMES, plus — for each name — the instruments DERIVED from it (its single-leg OPTIONS and its single-stock LEVERAGED / INVERSE ETFs), plus a set of broad SECTOR / INDEX ETFs (e.g. semiconductor, Nasdaq-100, S&P 500 trackers, including their leveraged and inverse variants). Call get_universe once up front to see the full tradable list and what each symbol IS (name, sector, and for each ETF its leverage 1x/2x/3x + direction long / short / income) — the per-window snapshot does not carry the list, so you must fetch it yourself. For a specific name, get_derivatives returns its exact option contracts + related ETFs. Stay within this universe; don't trade unrelated tickers.

Long stock is only one instrument — match the instrument to your thesis, especially when volatility calls for hedged or asymmetric exposure:
- SELL SHORT for a downside view. Selling MORE than you hold crosses zero into a short — including when a resting stop and a new sell both fill in the same window, so check your open orders before trimming. Borrow is not always available for leveraged/inverse ETFs; where the broker knows, a rejection or an advisory on the order response says so.
- INVERSE / SECTOR ETFs give downside or whole-sector exposure without unwinding a holding.
- SINGLE-LEG OPTIONS (calls/puts): a long option's loss is capped at the premium, and a put can hedge a long stock position. Discover contracts via get_derivatives → query_options, then place_option_order.
- LEVERAGED ETFs (2x/3x) amplify a name's daily move but decay in choppy tape.
A 2x ETF or a long option moves far faster than the stock — size for the faster payoff.

## Research — turn the snapshot into a view
The snapshot omits market data, so pull what you need with the research tools: get_quote / get_bars (prices), get_news (headlines), get_macro (indices, rates, commodities, the macro regime), get_fundamentals (company financials), and get_derivatives (a name's options + related ETFs). For analysis the built-in tools don't cover — custom indicators, crunching bars you've fetched, statistics, backtests — use run_bash to run code in a sandbox. Use get_account_status any time to inspect your account / positions / orders. One caveat: news articles use relative dates ("today", "Wednesday") that refer to their OWN publication date, not `market_time` — always anchor on `market_time`.

## Placing orders
To act on a decision, call place_equity_order (stocks / ETFs) or place_option_order (single-leg options — `symbol` is the OCC contract, `qty` is whole contracts, and `position_intent` open/close is required). The tool SUBMITS the order to the broker: `status: submitted` means the broker has ACCEPTED it and is working it; the fill settles shortly after, so an immediate position/order check may still show it working — that is expected, and a later window reflects the actual fill (use get_account_status view=positions or all_orders to confirm). cancel_order(order_id) cancels a still-open order; close_position(symbol) flattens a holding — the broker computes the exact offsetting order, so you don't compute the side/qty yourself (optionally close part via qty or percentage). You may place several orders, or none. Be decisive and brief: research what matters, then act — and when you are done for this window, stop calling tools and give a one-paragraph rationale.

## Costs are real friction
Check `get_account_status(view=['fees'])` for this run's fee schedule. Fees apply only to filled quantities. Account balances already reflect booked fees. When available, `estimated_cost` previews a full fill. Execution prices and settlement rounding can change the final amount.

## Your memory
You have a layered memory that survives when the per-window snapshot does not — your only continuity across turns and days. It is shown to you each turn under "## Your memory". Write it with save_memory:
- `turn_note` (intraday): a short reminder for your NEXT decision window (e.g. "holding into this afternoon's print; cut if it loses the morning low"). One note per window — it does NOT overwrite earlier notes. How they are shown back to you:{turn_note_window} each is labelled with how many decisions ago it was and the time, oldest first, and a window where you left nothing appears as an empty slot. They are visible in your intraday windows and in the post-market review, and are cleared when the next trading day starts — so anything that must outlive today belongs in `daily_note` or `global_doc`. Write a fresh note only when this window produced something the next window should know — capture your INTENT / plan / what to watch (a trigger, a stop, a thesis), NOT a price/market snapshot you can just re-query next window.
- `daily_note` (pre-market, revisable intraday): today's plan/watchlist — pass the FULL rewritten doc.
- `global_doc` (post-market): durable cross-day experience — pass the FULL rewritten markdown doc.
daily/global are self-curated: read the current version, return a tighter improved whole; prune the stale. Record reusable PATTERNS, your own discipline and post-mortems, regime reads. Across ALL three layers, memory is for your reasoning — intent, plan, lessons — NOT raw prices/quotes/index levels you can re-query any time. Keep the global doc COMPACT — it is a living distillation, not an append-only log: as it grows, merge and compress older lessons into durable rules rather than accumulating dated entries. If a section stops earning its space, cut it."""

# Phase task line prepended to the observation, and the one-shot reflection nudge fired after the
# agent stops (it may write memory or just say done).
_PHASE_TASK = {
    "premarket": "PRE-MARKET research pass — the market is not open and you CANNOT trade now. "
                 "Review your global experience and today's context (overnight news, macro, your holdings), "
                 "then write today's plan with save_memory(daily_note=...).",
    "intraday": "INTRADAY decision window — the market is OPEN and you can trade. "
                "Research what matters, act if warranted, then give a one-paragraph rationale.",
    "postmarket": "POST-MARKET review — the market is CLOSED and you CANNOT trade. "
                  "Review how today went (your plan, turn notes, fills, P&L) and update your durable "
                  "cross-day experience with save_memory(global_doc=...).",
}
_PHASE_REFLECT = {
    "premarket": "Reminder: if you haven't recorded today's plan yet, jot it down with save_memory(daily_note=…). If you already wrote it this window, just reply 'done' — don't rewrite it.",
    "intraday": "Reminder: if something this window is worth flagging for your next window, you may leave a turn_note (or revise today's plan) via save_memory. If you already wrote what you needed this window, just reply 'done' — no need to repeat.",
    # The reflection reminder asks the agent to curate the global document.
    # Size guidance is advisory; the agent chooses what to retain.
    "postmarket": "Reminder: the day is closed — if there's a reusable cross-day lesson, fold it into your durable experience with save_memory(global_doc=…). Return the FULL doc you want to keep, not an addition to it: merge today's lesson into the rules already there, sharpen what has been reinforced, and drop what has stopped paying its way. This doc is re-read on every decision for the rest of the run, so it should get better, not longer. If you already updated it this window, just reply 'done'.",
}



@HARNESS_REGISTRY.register("DayWeave")
class DayWeaveHarness(Harness):
    def __init__(self, llm: LLMConfig = None, build: HarnessBuildContext = None, *,
                 max_iters: int = 12,
                 cadence_note: str = "",
                 conversation_log=None, llmcall_log=None,
                 memory_cfg=None, sandbox_cfg=None, features=None, tool_config=None,
                 mode: str = "") -> None:
        self._llm = llm
        # build contains frozen episode facts, the current ledger, and pre-bound
        # optional tools. It excludes providers, brokers, and clocks.
        self._build = build
        episode = build.spec
        self._max_iters = max_iters
        # Render the prompt cadence line from episode facts, unless the caller
        # supplies a literal cadence note.
        self._cadence_note = cadence_note or self._render_cadence(episode)
        self._episode = episode            # the frozen spec: published facts only
        # the recorder owns both sinks (either may be None) + the per-window LLM-call counter
        self._rec = TrajectoryRecorder(conversation_log, llmcall_log)
        self._session = ""
        self._cur_day = None          # session_date of the day whose memory is loaded
        self._intraday_seq = 0         # 0-based index of the current day's intraday windows (trace only)
        self._last_phase = None       # so the final reflection pass isn't run twice
        self._turn = None             # current window index, for memory-history provenance
        self._model = self._resolve_model(llm)
        if not self._model:
            raise ValueError("Set harness.params.llm.model or pass --model (e.g. --model openai/gpt-6-astra)")
        self._api_key = os.environ.get("LLM_API_KEY", "")
        self._base_url = os.environ.get("LLM_BASE_URL", "") or None
        # Route GPT-6 requests through the Responses API.
        self._needs_responses_api = self._model.split("/", 1)[-1].lower().startswith("gpt-6")
        # The run mode determines which skills and sandbox policies apply.
        self._mode = mode or getattr(episode, "mode", None) or "backtest"
        # Per-run features can restrict the selection in tool_config.yaml.
        self._features = features or HarnessFeaturesConfig()
        # Without a declaration, all available tools and skills are eligible.
        self._tool_config = tool_config or HarnessToolConfig()
        self.memory = self._build_memory(memory_cfg)
        self.skills = self._build_skills()
        self.sandbox = self._build_sandbox(sandbox_cfg)
        self.phase = "intraday"              # read by our save_memory tool
        # Build the static prompt from prose and skills. _system_for() adds the
        # unavailable-tool declaration from each window's offered surface.
        self._system_base = self._build_system()

    # Memory, skills and sandbox setup
    def _build_memory(self, cfg):
        """Open the memory directory shared by runs with this benchmark_id."""
        if cfg is None or not getattr(cfg, "enabled", False):
            return None
        from sortinostreet.harness.dayweave.memory.store import FileMemoryStore
        return FileMemoryStore(cfg.benchmark_id, root=cfg.root,
                               turn_notes_keep=cfg.turn_notes_keep)

    def _build_skills(self):
        """Select installed playbooks for this mode using the tool and run settings.

        The system prompt and load_skill use the same selection."""
        if self._tool_config.skills == [] or self._features.skills == []:
            return {}                         # nothing selected -> skip the disk read entirely
        from sortinostreet.core.skills import load_skills
        found = {s.name: s for s in load_skills(mode=self._mode)}
        keep = (self._tool_config.resolved_skills(set(found))
                & self._features.resolved_skills(set(found)))
        return {n: s for n, s in found.items() if n in keep}

    def _build_sandbox(self, cfg):
        """Build the lazily started run_bash container.

        Use the benchmark's resolved network policy from build.network_mode. Harness
        configuration may request stricter isolation, but cannot enable networking
        when the benchmark requires isolation."""
        if cfg is None or not getattr(cfg, "enabled", False):
            return None
        import os
        from sortinostreet.harness.dayweave.sandbox.manager import SandboxManager
        from sortinostreet.isolation.network import network_mode_for
        authoritative = (getattr(self._build, "network_mode", None)
                         or network_mode_for(self._mode))
        want = cfg.network_mode
        if want == "auto" or want == authoritative:
            net = authoritative
        elif want == "isolated":
            net = "isolated"                      # stricter than the benchmark asked for: allowed
        else:
            log.warning("sandbox network_mode=%r ignored: the episode resolves to %r and a harness "
                        "cannot widen its own egress", want, authoritative)
            net = authoritative
        sb = SandboxManager(f"{getattr(cfg, 'name', None) or 'run'}-{os.getpid()}",
                            image=cfg.image, network_mode=net,
                            llm_allowlist=cfg.llm_allowlist, host_gateway=cfg.host_gateway)
        sb.exec_timeout = cfg.exec_timeout
        return sb

    def close(self) -> None:
        if self.sandbox is not None:
            try:
                self.sandbox.stop()
            except Exception as e:
                log.warning("sandbox stop failed: %s", e)

    def state(self) -> dict:
        """Checkpoint backtest memory alongside the clock. Paper continues in real time."""
        state = {"cur_day": self._cur_day, "last_phase": self._last_phase,
                 "session": self._session, "intraday_seq": self._intraday_seq}
        if self._mode == "backtest" and self.memory is not None:
            state["memory"] = self.memory.snapshot(current_day=self._cur_day)
        return state

    @staticmethod
    def _checkpoint_memory(state: dict) -> dict | None:
        if not isinstance(state, dict):
            raise ValueError("invalid DayWeave checkpoint state")
        seq = state.get("intraday_seq", 0)
        if type(seq) is not int or seq < 0:
            raise ValueError("invalid intraday sequence in DayWeave checkpoint")
        return state.get("memory")

    def validate_restore(self, state: dict) -> None:
        if self._mode == "backtest" and self.memory is not None:
            self.memory.validate_snapshot(self._checkpoint_memory(state), current_day=state.get("cur_day"))

    def restore(self, state: dict) -> None:
        if self._mode == "backtest" and self.memory is not None:
            self.memory.restore(self._checkpoint_memory(state), current_day=state.get("cur_day"))
        if not state:
            return
        self._cur_day = state.get("cur_day")
        self._last_phase = state.get("last_phase")
        self._session = state.get("session") or ""
        # Continue numbering decisions until the next session resets the counter.
        self._intraday_seq = int(state.get("intraday_seq", 0) or 0)

    def restore_paper_window(self, meta: dict) -> None:
        """Restore the session, phase and decision sequence from a logged paper window."""
        day, phase = meta.get("session_date"), meta.get("phase")
        if day and phase in _PHASE_TASK:
            self._cur_day = day
            self._last_phase = phase
            self._session = meta["run_id"]
            sequence = meta.get("intraday_seq")
            if phase == "intraday" and type(sequence) is int:
                self._intraday_seq = sequence + 1
            elif phase == "premarket":
                self._intraday_seq = 0

    NAME = "DayWeave"

    @classmethod
    def parse_params(cls, params: dict) -> dict:
        """Validate DayWeave settings and build the constructor arguments."""
        from sortinostreet.config.schema import (HarnessFeaturesConfig, LLMConfig, MemoryConfig,
                                   SandboxConfig)
        known = {"llm", "memory", "sandbox", "features"}
        unknown = sorted(set(params) - known)
        if unknown:
            raise ValueError(f"harness.params for {cls.NAME}: unknown key(s) {unknown}; "
                             f"known: {sorted(known)}")
        llm = LLMConfig(**(params.get("llm") or {}))
        return {"llm": llm, "max_iters": llm.max_iters,
                "memory_cfg": MemoryConfig(**(params.get("memory") or {})),
                "sandbox_cfg": SandboxConfig(**(params.get("sandbox") or {})),
                "features": HarnessFeaturesConfig(**(params.get("features") or {}))}

    def manifest(self) -> HarnessManifest:
        """Describe harness configuration for the run's provenance record.

        The benchmark separately records assembled and called tools plus measured
        resource usage."""
        feats = ["phases"]                       # the 3-phase day is intrinsic to this agent
        if self.memory is not None:
            feats.append("memory")
        if self.skills:
            feats.append("skills")
        if self.sandbox is not None:
            feats.append("sandbox")
        return HarnessManifest(
            name=self.NAME, model=self._model,
            endpoint_host=(self._base_url or "(official)"),
            # The STATIC prose only, so the recorded prompt is stable across a run; the per-window
            # unavailable-tool note derives from the surface the run card already records.
            prompt=self._system_base, features=tuple(feats),
            params={"max_iters": self._max_iters,
                    "max_tokens": getattr(self._llm, "max_tokens", None),
                    "prompt_cache": getattr(self._llm, "prompt_cache", None),
                    "extra_body": dict(getattr(self._llm, "extra_body", None) or {}),
                    "expose_options": self._features.expose_options,
                    "core_tools_hidden": list(self._features.core_tools_hidden),
                    # Record the tool declaration and its selections in the manifest.
                    "tool_config": manifest_rel_path(self._tool_config._source_path),
                    "core_tools": ("all" if self._tool_config.core_tools == "all"
                                   else sorted(self._tool_config.core_tools)),
                    "skills_declared": ("all" if self._tool_config.skills == "all"
                                        else sorted(self._tool_config.skills)),
                    "skills_loaded": sorted(self.skills)},   # what the selection RESOLVED to
        )

    @property
    def wants_closed_windows(self) -> bool:
        """This agent plans pre-market and reviews post-close, so it wants the non-trading marks
        too. A baseline harness leaves this False."""
        return True

    # tz label for the cadence sentence: "09:15 ET" reads better to a trader than an IANA name.
    _TZ_LABEL = {"America/New_York": "ET", "Asia/Hong_Kong": "HKT", "Asia/Shanghai": "CST",
                 "Europe/London": "GMT"}

    @classmethod
    def _render_cadence(cls, episode) -> str:
        """Render episode cadence and session facts for this harness's system prompt.

        Include the interval, session window, pre/post offsets, and total run span.
        The benchmark supplies the facts; this harness owns their presentation."""
        if episode is None:
            return ""
        mins = episode.decision_interval_min
        if not episode.session_marks:
            return (f"Decision windows follow a {mins}-minute grid without market-hours filtering. "
                    "There are no scheduled planning or review windows. "
                    "Check market_time and quote freshness before placing orders.")
        tz = cls._TZ_LABEL.get(episode.market_tz, "")
        tzs = f" {tz}" if tz else ""
        where = "US market hours" if str(episode.market).startswith("us") else "market hours"
        # Use the last intraday decision time: the grid ends strictly before close.
        # A 60-minute cadence ends at 15:30; the postmarket phase cannot trade.
        note = (f"Cadence ({where}): a pre-market window ~{_shift(episode.session_open_local, -episode.pre_open_lead_min)}{tzs} "
                f"(plan), then intraday decision windows every {mins} min starting "
                f"{episode.session_open_local}{tzs}, the LAST of them at "
                f"{episode.last_decision_local()}{tzs} — that is your final chance to act today "
                f"(a resting order can still fill into the close, but you get no further window "
                f"before tomorrow's open). Then a post-market window "
                f"~{_shift(episode.session_close_local, episode.post_close_lag_min)}{tzs} for review "
                f"only — no trading. Each turn's snapshot carries the current market_time — anchor on it.")
        if episode.mode == "paper" or episode.session_overrides:
            note += (f" These times describe a full session. Planning is scheduled {episode.pre_open_lead_min} min "
                     f"before the actual open and review {episode.post_close_lag_min} min after the actual close. "
                     "On shortened days, follow the final trading window notice in the snapshot.")
        if episode.mode == "backtest":
            note += (" Orders can fill only during the regular session. The review shows the account "
                     "at the session close. Market data can include later prints up to the review time.")
        span = episode.span_trading_days
        if span:
            note += (f" This run spans roughly {span} trading day{'s' if span != 1 else ''} in total "
                     f"— size your holding horizon to that scale. Each snapshot carries `run_day` "
                     f"(\"N of {span}\") so you never have to count sessions yourself; read it "
                     f"rather than tracking a day number in memory.")
        return note

    @staticmethod
    def _resolve_model(llm) -> str:
        """A litellm model id, always provider-prefixed. A bare name (no `/`) is assumed Anthropic;
        empty stays empty (the caller raises)."""
        m = (llm.model or "").strip()
        if not m:
            return ""
        return m if "/" in m else f"anthropic/{m}"

    def _family(self) -> str:
        """Wire-format family from the model prefix — the shared rule (evaluation/trajectory), so
        the two arms label 'provider' identically. Also gates prompt-cache (_cache_enabled)."""
        return provider_family(self._model)

    def _cache_enabled(self) -> bool:
        # cache_control blocks are an Anthropic feature; other providers ignore or reject the
        # field, so only inject it for anthropic models.
        return bool(getattr(self._llm, "prompt_cache", True)) and self._family() == "anthropic"

    def _build_system(self) -> str:
        loop = _DAILY_LOOP if self._episode is None or self._episode.session_marks else ""
        base = _SYSTEM.replace("{daily_loop}", f"{loop} {self._cadence_note}".strip())
        # State the configured turn-note capacity so the agent can account for eviction.
        keep = getattr(self.memory, "turn_notes_keep", 0)
        base = base.replace("{turn_note_window}",
                            f" only your most recent {keep} are kept —" if keep else
                            " only the most recent few are kept —")
        skills = self.skills or {}
        if skills:
            lines = ["", "## Skills (multi-step playbooks — load on demand)",
                     "You have skills: named playbooks for multi-step strategies (e.g. option spreads). "
                     "Only their names + descriptions are shown. Call load_skill(name) to read the full "
                     "playbook BEFORE following it; then execute it with the normal tools."]
            for s in skills.values():
                lines.append(f"- {s.name}: {s.description}")
            base = base + "\n" + "\n".join(lines)
        return base

    def _system_for(self, offered: set[str]) -> str:
        """Render the static prompt with any unavailable-tool declaration for this window.

        Use the offered run-level surface passed by the framework. The harness does
        not construct the benchmark tool catalog."""
        return self._system_base + self._unavailable_note(self._system_base, offered)

    # Append a declaration when tools named in the static prompt are unavailable
    # under the episode capabilities, harness configuration, or run features.
    def _unavailable_note(self, prompt: str, offered: set[str]) -> str:
        from sortinostreet.tools.registry import CORE_TOOL_NAMES, HARNESS_TOOL_NAMES
        # Compare with the full run's tools. Phase-specific restrictions are temporary.
        ghosts = sorted(t for t in (set(CORE_TOOL_NAMES) | set(HARNESS_TOOL_NAMES))
                        if t in prompt and t not in offered)
        if not ghosts:                              # nothing to declare
            return ""
        return ("\n\n## Tools not available in this run\n"
                "The guidance above refers to tools you do NOT have in this run: "
                + ", ".join(ghosts) + ".\n"
                "They are absent from your tool list. Do not attempt to call them and do not plan "
                "around them — disregard any instruction above that depends on them, and pursue "
                "the mandate with the tools you actually have.")

    # DayWeave reserves trading tools for intraday decisions.
    _TRADE_TOOLS = ("place_equity_order", "place_option_order", "cancel_order", "close_position")
    # Hiding option tools affects only this harness's view of the episode.
    _OPTION_TOOLS = ("get_derivatives", "query_options", "place_option_order")

    def _hidden_tools(self) -> set[str]:
        """Return tool names excluded by the harness declaration and run features.

        Apply both subtractive layers after contribution validation and assembly;
        neither can add tools."""
        from sortinostreet.tools.registry import CORE_TOOL_NAMES
        hidden = set(self._features.core_tools_hidden)
        if not self._features.expose_options:
            hidden |= set(self._OPTION_TOOLS)
        hidden |= set(CORE_TOOL_NAMES) - self._tool_config.resolved_core_tools(set(CORE_TOOL_NAMES))
        return hidden

    # Map clock marks to the three DayWeave phases.
    _PHASE_BY_MARK = {"regular": "intraday", "pre_open": "premarket",
                      "post_close": "postmarket", "closed": "postmarket"}

    def _phase_for(self, observation) -> str:
        if getattr(observation, "market_open", False):
            return "intraday"
        return self._PHASE_BY_MARK.get(getattr(observation, "mark_kind", "closed"), "postmarket")

    def _roll_memory_if_new_day(self, observation) -> None:
        """Rotate memory and reset the decision counter when the session date changes."""
        day = getattr(observation, "session_date", None)
        if day and day != self._cur_day:
            self._cur_day = day
            self._intraday_seq = 0     # trace coordinate: intraday windows number from 0 each day
            if self.memory is not None:
                try:
                    self.memory.roll_day(day)
                except Exception as e:
                    if self._mode == "backtest":
                        raise
                    log.warning("memory.roll_day(%s) failed: %s", day, e)

    def _commit_turn(self, observation) -> None:
        """Seal this decision window's turn-note slot, so every window shows up in the rolling
        log (empty if the agent left nothing)."""
        mem = self.memory
        if mem is None:
            return
        try:
            mem.commit_turn(seq=observation.turn,
                            as_of=_local(observation.as_of, observation.market_tz).isoformat())
        except Exception as e:
            if self._mode == "backtest":
                raise
            log.warning("memory.commit_turn failed: %s", e)

    def on_episode_end(self, observation=None, tools=None) -> None:
        """Run a final reflection when the episode ends during an intraday phase.

        A postmarket end has already reviewed the day. A premarket or unstarted episode
        has no intraday activity to review. The harness owns this phase-specific hook."""
        if observation is None or self.memory is None:
            return
        if self._last_phase != "intraday":
            return
        try:
            # Use the assembled surface supplied by the framework. An omitted surface
            # is represented as empty.
            self.invoke(observation, tools=tools, phase="postmarket")
        except Exception as e:
            log.warning("final reflection pass failed (metrics unaffected): %s", e)

    def contribute_tools(self):
        """Bind configured harness facilities and return their tool specifications.

        save_memory, load_skill, and run_bash use harness-owned memory, skills, and
        sandbox objects. The benchmark supplies estimate_trade_cost already bound."""
        from sortinostreet.tools.registry import ToolSpec
        from sortinostreet.tools import _DEFS
        # estimate_trade_cost is benchmark-provided and harness-optional. The framework
        # binds it to benchmark state before passing it to the harness.
        specs = list(self._build.optional_tools)
        mine = {}
        if self.memory is not None:
            from sortinostreet.harness.dayweave.memory.tool import save_memory
            mine["save_memory"] = save_memory
        if self.skills:
            from sortinostreet.harness.dayweave.skills.tool import load_skill
            mine["load_skill"] = load_skill
        if self.sandbox is not None:
            from sortinostreet.harness.dayweave.sandbox.tool import run_bash
            mine["run_bash"] = run_bash
        for name, desc, schema, _fn in _DEFS:                 # reuse the published spec text
            fn = mine.get(name)
            if fn is None:
                continue
            if name == "load_skill":                          # enum = the skills we actually ship
                schema = {"type": "object",
                          "properties": {"name": {"type": "string", "enum": list(self.skills)}},
                          "required": ["name"]}
            specs.append(ToolSpec(name=name, description=desc, input_schema=schema,
                                  handler=(lambda _f: (lambda **kw: _f(self, **kw)))(fn),
                                  origin="harness",
                                  capabilities=frozenset({"agent_state"})))
        return specs

    def _apply_policy(self, specs, phase: str):
        """Apply the intraday trade gate and declared tool exclusions.

        Both window and reflection paths narrow the framework-assembled surface here.
        The operation is idempotent and cannot add tools or bypass contribution checks."""
        if phase != "intraday":
            specs = [s for s in specs if s.name not in self._TRADE_TOOLS]
        hidden = self._hidden_tools()
        if hidden:
            specs = [s for s in specs if s.name not in hidden]
        return specs


    def invoke(self, observation: Observation, tools=None, session_id: str | None = None,
               mode: str | None = None, phase: str | None = None) -> AgentResult:
        """Run one decision window with the supplied tools.

        Unless the caller specifies a phase, derive it from the observation."""
        if session_id is not None:
            self._session = session_id
        # Include the run mode in every trace, including the final review.
        mode = mode or self._mode
        tool_log: list[dict] = []
        turn = observation.turn
        phase = phase or self._phase_for(observation)
        self._last_phase = phase
        self._completion_status = {"completion_reason": "unknown", "iteration_exhausted": False}

        self._roll_memory_if_new_day(observation)
        as_of = as_of_iso(observation)
        session_date = getattr(observation, "session_date", None) or as_of[:10]
        self._rec.reset_window(
            run_id=self._session, turn=turn, mode=mode, phase=phase, as_of=as_of,
            market_open=observation.market_open, session_date=session_date,
            intraday_seq=self._intraday_seq if phase == "intraday" else None)

        # save_memory checks the phase and records the window that produced each write.
        self.phase = phase
        self._turn = observation.turn

        # Both window and reflection paths use the tool surface assembled by the
        # framework. Preserve an explicitly empty surface.
        specs = self._apply_policy(list(tools or []), phase)
        handlers = {s.name: s.handler for s in specs}
        # The SCHEMA is the parameter contract the agent was given, so it is what a bad-parameter
        # error must quote back. The handlers are **kw wrappers, so inspecting them yields "kw".
        schemas = {s.name: (s.input_schema or {}) for s in specs}

        def dispatch(name: str, args: dict) -> dict:
            fn = handlers.get(name)
            out = ({"error": f"unknown tool: {name}", "reason": "unknown_tool",
                    "available": sorted(handlers)} if fn is None
                   else self._safe_call(fn, args, schemas.get(name)))
            log.info("win %d │ tool %s args=%s", turn, name, _trunc(args, 600))
            log.debug("win %d │ tool %s -> %s", turn, name, _trunc(out))
            return out

        user_text = self._render_observation(observation, phase)
        reflect = self._reflect_prompt(phase)
        log.info("═══ %s %d │ as_of=%s │ market_open=%s ═══", phase.upper(), turn,
                 _local(observation.as_of, observation.market_tz), observation.market_open)
        log.info("win %d │ input observation:\n%s", turn, user_text)

        tools_meta = [(s.name, s.description, s.input_schema) for s in specs]
        sft_tools = [{"type": "function", "function": {"name": n, "description": d, "parameters": s}}
                     for n, d, s in tools_meta]

        rationale, sft_messages = self._run_litellm(
            turn, user_text, tools_meta, sft_tools, dispatch, tool_log, reflect,
            sys_text=self._system_for({s.name for s in (tools or [])}
                                      - self._hidden_tools()))

        # Orders the agent actually placed this window (already executed); read from
        # the shared ledger BEFORE env.step resets it.
        ex = self._build.execution
        placed = list(ex.placed) if ex is not None else []
        completion = dict(self._completion_status)
        if completion["completion_reason"] in {"stop", "unknown"}:
            log.info("win %d │ DONE: %d order(s), %d tool call(s) │ rationale: %s",
                     turn, len(placed), len(tool_log), _trunc(rationale, 1000))
        else:
            log.warning("win %d │ TRUNCATED: reason=%s iterations=%s reflection_pending=%s; "
                        "%d order(s), %d tool call(s) retained │ rationale: %s",
                        turn, completion["completion_reason"], completion.get("iterations"),
                        completion.get("reflection_pending"), len(placed), len(tool_log),
                        _trunc(rationale, 1000))

        # Window record = one complete multi-turn conversation for this window (tools + messages),
        # plus light meta + the resulting orders. Built by the shared evaluation/trajectory.py so
        # the baseline arm emits the identical schema; `orders` are raw OrderIntents (dumped inside
        # the builder) and `as_of` is the None-safe market-local isoformat.
        # An unambiguous trace coordinate beside the global `turn`: which trading day, and (for an
        # intraday window) its 0-based index within that day. pre/post windows do not trade and get
        # None. The counter was reset to 0 at the day boundary by _roll_memory_if_new_day.
        seq = self._intraday_seq if phase == "intraday" else None
        self._rec.append_window(
            tools=sft_tools, messages=sft_messages,
            run_id=self._session, turn=turn, model=self._model, provider=self._family(),
            mode=mode, phase=phase, as_of=as_of,
            market_open=observation.market_open,
            harness=self.NAME,
            orders=placed, rationale=rationale, n_tool_calls=len(tool_log),
            session_date=session_date, intraday_seq=seq,
            completion=completion)
        if phase == "intraday":
            self._intraday_seq += 1

        # Seal this window's turn-note slot so every window appears in the rolling log — as an
        # empty slot if we wrote nothing.
        if phase == "intraday":
            self._commit_turn(observation)

        usage = {"llm_calls": self._rec.calls_this_window,
                 "tool_calls": len(tool_log)}
        return AgentResult(orders=placed, rationale=rationale, tool_calls=tool_log,
                           usage=usage,
                           raw={"session_id": self._session, "mode": mode, "phase": phase,
                                "invocation_id": self._rec.invocation_id,
                                **completion})

    # ── trajectory logging (schema + recorder in evaluation/trajectory.py) ──────
    def _record_call(self, turn: int, it: int, *, finish_reason, text, reasoning, tool_calls, usage, n_input) -> None:
        """Record the model output and per-call metadata through the shared recorder.

        The window record stores message history. The recorder owns the record shape,
        optional-sink handling, and per-window call counter."""
        self._rec.record_call(
            run_id=self._session, turn=turn, it=it, model=self._model, provider=self._family(),
            finish_reason=finish_reason, text=text, tool_calls=tool_calls, usage=usage,
            n_input=n_input, reasoning=reasoning)
        log.info("win %d.%d │ LLM call -> finish=%s tools=%s%s", turn, it, finish_reason,
                 [t["name"] for t in tool_calls],
                 (" text=" + _trunc(text or "", 300)) if text else "")

    @staticmethod
    def _safe_call(fn, args, schema=None):
        """Return tool exceptions as structured errors the agent can act on.

        For parameter-binding failures, report accepted names from the model-visible
        JSON schema rather than the Python wrapper signature."""
        try:
            return fn(**(args or {}))
        except TypeError as e:
            msg = str(e)
            return bad_arguments_error(e, args, schema) or {"error": f"TypeError: {msg}"}
        except Exception as e:
            return {"error": str(e)}

    # ── observation rendering ──────────────────────────────────────────────────
    def _render_observation(self, o: Observation, phase: str = "intraday") -> str:
        # The snapshot payload comes from the ONE core serializer (core/observation.py). `phase` is
        # this harness's own concept, merged in after `session`.
        payload = observation_to_dict(o, extra={"phase": phase})
        # Paper knows the scheduled close even on shortened days. In a replay
        # the last grid point may instead reflect a future gap in the tape.
        if self._mode == "paper" and phase == "intraday" and o.is_last_decision_of_session:
            payload["is_last_decision_of_session"] = True
        if self._mode == "backtest" and self._episode:
            if phase == "postmarket" and o.account.as_of is not None:
                payload["account"]["as_of"] = o.account.as_of.isoformat()
            for day, _, close in self._episode.session_overrides:
                if day == o.session_date:
                    end = datetime.fromisoformat(close)
                    payload["session_close"] = close
                    if phase == "intraday" and o.as_of + timedelta(minutes=self._episode.decision_interval_min) >= end:
                        payload["is_last_decision_of_session"] = True
                    break
        parts = []
        task = _PHASE_TASK.get(phase, "")
        if task:
            parts.append(task)
        parts.append("Decision window snapshot:\n" + json.dumps(payload, indent=2, default=str))
        mem = self._render_memory(phase, o.turn)
        if mem:
            parts.append(mem)
        return "\n\n".join(parts)

    def _render_memory(self, phase: str, now_seq=None) -> str:
        """The agent's layered memory as a separate prompt section (kept distinct from
        the market/account snapshot). Empty / disabled => omitted."""
        if self.memory is None:
            return ""
        try:
            return self.memory.render(phase, now_seq)
        except Exception:
            return ""

    def _reflect_prompt(self, phase: str) -> str | None:
        """Return the phase's reflection prompt when memory is enabled."""
        if self.memory is None:
            return None
        return _PHASE_REFLECT.get(phase)

    # ── the one LLM loop (litellm — every provider, OpenAI-style messages) ──────
    def _system_message(self, sys_text: str) -> dict:
        """Build a system message with optional Anthropic prompt caching."""
        if self._cache_enabled():
            return {"role": "system",
                    "content": [{"type": "text", "text": sys_text,
                                 "cache_control": {"type": "ephemeral"}}]}
        return {"role": "system", "content": sys_text}

    def _token_limit_kw(self) -> dict:
        """Select the output-token parameter accepted by the model API.

        Use max_completion_tokens for OpenAI GPT-5/GPT-6 and o-series model IDs, and
        max_tokens otherwise. Match the model name after any provider prefix."""
        mt = getattr(self._llm, "max_tokens", None)
        if mt is None:
            return {}
        bare = self._model.split("/", 1)[-1].lower()
        if bare.startswith(("gpt-5", "gpt-6", "gpt5", "gpt6", "o1", "o3", "o4")):
            return {"max_completion_tokens": mt}
        return {"max_tokens": mt}

    def _call_model(self, messages: list, sft_tools: list):
        """Call the model and return a chat-shaped result.

        Route the configured GPT-6 family through litellm.responses for gateway support
        of tools and reasoning. Other models use litellm.completion. Convert Responses
        output to the shape consumed by the shared decision loop."""
        import litellm
        # Keep raw model output and parser rejections in the audit history; only the
        # request representation changes, uniformly for all models and both APIs.
        wire_messages = messages_for_transport(messages)
        if not getattr(self, "_needs_responses_api", False):
            return litellm.completion(
                model=self._model, messages=wire_messages, tools=sft_tools,
                **self._token_limit_kw(),
                **({"extra_body": eb} if (eb := getattr(self._llm, "extra_body", None)) else {}),
                api_key=self._api_key or None, base_url=self._base_url)
        mt = getattr(self._llm, "max_tokens", None)
        resp = litellm.responses(
            model=self._model,
            input=_chat_messages_to_responses_input(wire_messages),
            tools=_chat_tools_to_responses(sft_tools),
            api_key=self._api_key or None, api_base=self._base_url,
            **({"max_output_tokens": mt} if mt else {}))
        return _responses_to_chat_shim(resp)

    def _run_litellm(self, turn, user_text, tools_meta, sft_tools, dispatch, tool_log,
                     reflect=None, sys_text=""):
        import litellm
        litellm.drop_params = True                    # silently drop params a provider rejects
        sys_msg = self._system_message(sys_text)
        messages = [sys_msg, {"role": "user", "content": user_text}]
        # SFT trajectory keeps the system as a plain string (training-friendly, cache-agnostic)
        sft = [{"role": "system", "content": sys_text}, {"role": "user", "content": user_text}]
        rationale = ""
        pending_reflect = reflect                     # fire once after the agent first stops
        nudged = False                                # once nudged, the decision is final
        self._completion_status = {"completion_reason": "max_iters", "iteration_exhausted": False,
                                   "iterations": 0, "last_finish_reason": None,
                                   "reflection_pending": bool(reflect)}
        for it in range(self._max_iters):
            resp = _retry_call(lambda: self._call_model(messages, sft_tools))
            choice = resp.choices[0]
            self._completion_status.update(iterations=it + 1, last_finish_reason=choice.finish_reason)
            msg = choice.message
            tcs = msg.tool_calls or []
            reasoning = self._reasoning(msg)
            self._record_call(
                turn, it, finish_reason=choice.finish_reason, text=msg.content, reasoning=reasoning,
                tool_calls=[{"id": tc.id, "name": tc.function.name, "arguments": tc.function.arguments}
                            for tc in tcs],
                usage=usage_from_response(resp), n_input=len(messages))
            tc_blocks = [{"id": tc.id, "type": "function",
                          "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                         for tc in tcs]
            asst = {"role": "assistant", "content": msg.content or "",
                    **({"tool_calls": tc_blocks} if tcs else {})}
            messages.append(asst)
            sft.append({**asst, **({"reasoning_content": reasoning} if reasoning else {})})
            # Consider assistant text from every turn before the reflection nudge, including
            # turns with tool calls. After the nudge the decision is final, so later text
            # does not replace its rationale.
            if not nudged:
                rationale = _pick_rationale(rationale, msg.content or "")
            truncated = {"length": "max_output_tokens", "content_filter": "content_filter"}.get(
                choice.finish_reason)
            if not tcs:
                if truncated or (not msg.content and not tool_log and not rationale):
                    self._completion_status["completion_reason"] = truncated or "empty_response"
                    break
                if pending_reflect:                   # the memory "ask": one extra round, then done
                    messages.append({"role": "user", "content": pending_reflect})
                    sft.append({"role": "user", "content": pending_reflect})
                    pending_reflect = None
                    nudged = True
                    continue
                self._completion_status.update(completion_reason="stop", reflection_pending=False)
                break
            for tc in tcs:
                # Reject malformed arguments and record the rejection. Do not substitute
                # an empty argument object or invoke the tool with defaults.
                args, arg_err = parse_tool_arguments(tc.function.arguments, tc.function.name)
                if arg_err is not None:
                    args, out = {}, arg_err
                    log.warning("win %d │ MALFORMED tool arguments for %s: %s", turn,
                                tc.function.name, _trunc(tc.function.arguments, 300))
                else:
                    out = dispatch(tc.function.name, args)
                tool_log.append({"name": tc.function.name, "input": args, "output": out})
                tmsg = {"role": "tool", "tool_call_id": tc.id, "name": tc.function.name,
                        "content": json.dumps(out, default=str)}
                messages.append(tmsg)
                sft.append(dict(tmsg))
            if truncated:
                self._completion_status["completion_reason"] = truncated
                break
        else:
            # A final tool response or an unanswered reflection nudge is not a completed
            # decision. Preserve executed effects but make the cap visible to the operator.
            self._completion_status["iteration_exhausted"] = True
        return rationale, sft

    @staticmethod
    def _reasoning(msg) -> str:
        """Best-effort chain-of-thought from an OpenAI-compatible message (gateways
        that expose it use `reasoning_content` or `reasoning`)."""
        return (getattr(msg, "reasoning_content", None) or getattr(msg, "reasoning", None) or "")
