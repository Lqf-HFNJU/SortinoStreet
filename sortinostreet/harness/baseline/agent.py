"""Baseline ReAct harness over the benchmark's core tool catalog.

Uses one system prompt and stops when the model stops calling tools. It has no
memory, skills, sandbox, daily phases, or reflection pass. Model calls retry
with backoff; persistent window failures propagate to the framework.

Configure LLM_API_KEY and optional LLM_BASE_URL through the environment. Select
this harness with --harness baseline and choose a provider-prefixed --model."""
from __future__ import annotations

import json
import logging
import os
import time

from sortinostreet.__about__ import APP_NAME
from sortinostreet.core.contracts import bad_arguments_error, manifest_rel_path, parse_tool_arguments
from sortinostreet.core.models import Observation
from sortinostreet.core.observation import observation_to_dict
from sortinostreet.core.registry import HARNESS_REGISTRY
from sortinostreet.evaluation.trajectory import (TrajectoryRecorder, as_of_iso, provider_family,
                                   usage_from_response)
from sortinostreet.harness.base import AgentResult, Harness, HarnessManifest
from sortinostreet.harness.tool_protocol import messages_for_transport

log = logging.getLogger(f"{APP_NAME}.baseline")

_SYSTEM = """You are a professional portfolio manager responsible for a live brokerage account. You manage this capital continuously over an ongoing stretch of trading days, watching the market in recurring decision windows through each session, day after day. Your mandate is to deliver steady, resilient returns THROUGH turbulent and volatile markets — compounding capital over the long run while protecting it through drawdowns, not chasing gains in calm tape alone. You pursue this by building and adjusting positions across stocks, ETFs, and options — based on your analysis of value, catalysts, and market conditions. This is an investment mandate: you allocate capital to considered positions, not a venue for short-term speculation.

## Decision windows
Each decision window starts a fresh conversation. You receive a thin snapshot: `market_time` and `session` (the market's LOCAL time and whether it is REGULAR or CLOSED — reason in this clock, not your own), `run_day` when available (which trading day of the run this is and the total run length), your account (cash / equity / buying power, plus available P&L and exposure measures), and your open positions. When available, `working_orders` shows orders resting unfilled, what would trigger them, and the `id` to cancel them by; these keep working between your windows, so read them before adding another order in the same name. When present, `fills_since_last_decision` reports what actually executed since you last looked. Use get_account_status to inspect positions, orders, or executions when needed. The snapshot carries no external research data; choose what to research, then act. Read `run_day` rather than tracking a day number yourself, and size your holding horizon to the run length. Use only the tools whose schemas are supplied for the current window; disregard guidance that depends on tools absent from that list.

## What you can trade — your opportunity set
Your universe is a fixed set of underlying NAMES, plus — for each name — the instruments DERIVED from it (its single-leg OPTIONS and its single-stock LEVERAGED / INVERSE ETFs), plus a set of broad SECTOR / INDEX ETFs (e.g. semiconductor, Nasdaq-100, S&P 500 trackers, including their leveraged and inverse variants). Call get_universe once up front to see the full tradable list and what each symbol IS (name, sector, and for each ETF its leverage 1x/2x/3x + direction long / short / income) — the per-window snapshot does not carry the list, so you must fetch it yourself. For a specific name, get_derivatives returns its exact option contracts + related ETFs. Stay within this universe; don't trade unrelated tickers.

Long stock is only one instrument — match the instrument to your thesis, especially when volatility calls for hedged or asymmetric exposure:
- SELL SHORT for a downside view. Selling MORE than you hold crosses zero into a short — including when a resting stop and a new sell both fill in the same window, so check your open orders before trimming. Borrow is not always available for leveraged/inverse ETFs; where the broker knows, a rejection or an advisory on the order response says so.
- INVERSE / SECTOR ETFs give downside or whole-sector exposure without unwinding a holding.
- SINGLE-LEG OPTIONS (calls/puts): a long option's loss is capped at the premium, and a put can hedge a long stock position. Discover contracts via get_derivatives → query_options, then place_option_order.
- LEVERAGED ETFs (2x/3x) amplify a name's daily move but decay in choppy tape.
A 2x ETF or a long option moves far faster than the stock — size for the faster payoff.

## Research — turn the snapshot into a view
The snapshot omits market data, so pull what you need with the research tools: get_quote / get_bars (prices), get_news (headlines), get_macro (indices, rates, commodities, the macro regime), get_fundamentals (company financials), and get_derivatives (a name's options + related ETFs). Use get_account_status any time to inspect your account / positions / orders. One caveat: news articles use relative dates ("today", "Wednesday") that refer to their OWN publication date, not `market_time` — always anchor on `market_time`.

## Placing orders
To act on a decision, call place_equity_order (stocks / ETFs) or place_option_order (single-leg options — `symbol` is the OCC contract, `qty` is whole contracts, and `position_intent` open/close is required). The tool SUBMITS the order to the broker: `status: submitted` means the broker has ACCEPTED it and is working it; the fill settles shortly after, so an immediate position/order check may still show it working — that is expected, and a later window reflects the actual fill (use get_account_status view=positions or all_orders to confirm). cancel_order(order_id) cancels a still-open order; close_position(symbol) flattens a holding — the broker computes the exact offsetting order, so you don't compute the side/qty yourself (optionally close part via qty or percentage). You may place several orders, or none. Be decisive and brief: research what matters, then act — and when you are done for this window, stop calling tools and give a one-paragraph rationale.

## Costs are real friction
Check `get_account_status(view=['fees'])` for this run's fee schedule. Fees apply only to filled quantities. Account balances already reflect booked fees. When available, `estimated_cost` previews a full fill. Execution prices and settlement rounding can change the final amount."""


@HARNESS_REGISTRY.register("baseline")
class BaselineHarness(Harness):
    NAME = "baseline"

    @classmethod
    def parse_params(cls, params: dict) -> dict:
        """Read llm and features; accept and ignore memory and sandbox settings.

        This lets paired runs use a shared configuration for both harnesses."""
        from sortinostreet.config.schema import HarnessFeaturesConfig, LLMConfig
        llm = LLMConfig(**(params.get("llm") or {}))
        return {"llm": llm, "max_iters": llm.max_iters,
                "features": HarnessFeaturesConfig(**(params.get("features") or {}))}

    def __init__(self, llm=None, build=None, *, max_iters: int = 12, model: str = "",
                 max_tokens: int = 4096, retry: int = 5,
                 conversation_log=None, llmcall_log=None, mode: str = "paper",
                 tool_config=None, features=None,
                 **_ignored) -> None:
        # Accept a HarnessBuildContext containing episode facts, the current execution
        # ledger, and pre-bound optional tools. The framework passes the core tool
        # surface to invoke(); this harness has no provider, broker, or clock access.
        self._build = build
        # Load this arm's tool declaration and the run's subtractive feature settings.
        # The default declaration offers all core tools; both layers can narrow it.
        from sortinostreet.config.schema import HarnessFeaturesConfig, HarnessToolConfig
        self._tool_config = tool_config or HarnessToolConfig()
        self._features = features or HarnessFeaturesConfig()
        self._model = model or getattr(llm, "model", "") or os.environ.get("LLM_MODEL", "")
        if not self._model:
            raise ValueError("baseline harness needs a model (--model / llm.model / $LLM_MODEL)")
        self._max_tokens = int(getattr(llm, "max_tokens", None) or max_tokens)
        # Forward the same provider-specific request fields as DayWeave.
        self._extra_body = dict(getattr(llm, "extra_body", None) or {})
        self._max_iters = int(max_iters)
        self._retry = int(retry)
        self._api_key = os.environ.get("LLM_API_KEY", "")
        self._base_url = os.environ.get("LLM_BASE_URL", "") or None
        # Both harnesses use the same schema for decision windows and model calls.
        self._rec = TrajectoryRecorder(conversation_log, llmcall_log)
        self._mode = mode                    # "paper"/"backtest" — provenance label only
        self._session = ""
        self._trace_day: str | None = None
        self._intraday_seq = 0
        # Wire-format family from the model prefix — the shared rule, so the two arms' trajectory
        # records label "provider" identically.
        self._provider = provider_family(self._model)

    # ── provenance ────────────────────────────────────────────────────────────
    def manifest(self) -> HarnessManifest:
        return HarnessManifest(
            name=self.NAME, model=self._model,
            endpoint_host=(self._base_url or "(official)"),
            prompt=_SYSTEM, features=(),          # no features: that absence is the arm
            params={"max_iters": self._max_iters, "max_tokens": self._max_tokens,
                    "extra_body": dict(self._extra_body),
                    # tool_config.yaml is NOT part of Config, so name the file this arm was handed
                    # (None = none shipped, schema defaults applied) and what it resolved to. Two
                    # arms with identical declarations are still distinguishable by their source.
                    "tool_config": manifest_rel_path(self._tool_config._source_path),
                    "core_tools": ("all" if self._tool_config.core_tools == "all"
                                   else sorted(self._tool_config.core_tools)),
                    "skills_declared": ("all" if self._tool_config.skills == "all"
                                        else sorted(self._tool_config.skills))},
        )

    # wants_closed_windows stays False: a baseline only trades, so it is never invoked at
    # pre-open / post-close marks and has no day structure.

    def state(self) -> dict:
        """Only trace coordinates cross a resume; the baseline keeps no trading memory."""
        return {"session": self._session, "session_date": self._trace_day,
                "intraday_seq": self._intraday_seq}

    def restore(self, state: dict) -> None:
        if not state:
            return
        self._session = state.get("session") or ""
        self._trace_day = state.get("session_date")
        self._intraday_seq = int(state.get("intraday_seq", 0) or 0)

    def restore_paper_window(self, meta: dict) -> None:
        """Advance past a logged paper attempt interrupted before its state was saved."""
        sequence = meta.get("intraday_seq")
        if meta.get("session_date") and type(sequence) is int:
            self._session = meta["run_id"]
            self._trace_day = meta["session_date"]
            self._intraday_seq = sequence + 1

    # ── the loop ──────────────────────────────────────────────────────────────
    def invoke(self, observation: Observation, tools=None, session_id: str | None = None,
               **_ignored) -> AgentResult:
        import litellm

        if session_id:
            self._session = session_id
        turn = observation.turn
        as_of = as_of_iso(observation)
        session_date = getattr(observation, "session_date", None) or as_of[:10]
        if session_date != self._trace_day:
            self._trace_day = session_date
            self._intraday_seq = 0
        self._rec.reset_window(
            run_id=self._session, turn=turn, mode=self._mode, phase="intraday", as_of=as_of,
            market_open=observation.market_open, session_date=session_date,
            intraday_seq=self._intraday_seq)

        # The framework assembles and passes the surface in. An empty one is a real state.
        specs = list(tools or [])
        hidden = self._hidden_tools()
        if hidden:                    # subtractive only, applied AFTER assembly (never widens)
            specs = [s for s in specs if s.name not in hidden]
        handlers = {s.name: s.handler for s in specs}
        # The schema is the parameter contract handed to the model, so it is what a bad-parameter
        # error quotes back (the handlers are **kw wrappers — inspecting them yields "kw").
        schemas = {s.name: (s.input_schema or {}) for s in specs}
        defs = [{"type": "function",
                 "function": {"name": s.name, "description": s.description,
                              "parameters": s.input_schema}} for s in specs]

        messages = [
            {"role": "system", "content": _SYSTEM},
            {"role": "user",
             "content": json.dumps(observation_to_dict(observation), indent=2, default=str)},
        ]
        rationale, calls, llm_calls = "", [], 0
        t0 = time.time()
        for it in range(self._max_iters):
            n_input = len(messages)
            resp = self._complete(litellm, messages, defs)
            llm_calls += 1
            msg = resp.choices[0].message
            tcs = msg.tool_calls or []
            self._record_call(turn, it, resp, msg, tcs, n_input)
            messages.append({"role": "assistant", "content": msg.content or "",
                             **({"tool_calls": [
                                 {"id": tc.id, "type": "function",
                                  "function": {"name": tc.function.name,
                                               "arguments": tc.function.arguments}}
                                 for tc in tcs]} if tcs else {})})
            if not tcs:
                rationale = msg.content or rationale
                break
            for tc in tcs:
                # Reject malformed arguments through the shared strict parser.
                args, arg_err = parse_tool_arguments(tc.function.arguments, tc.function.name)
                fn = handlers.get(tc.function.name)
                if arg_err is not None:
                    args, out = {}, arg_err
                elif fn is None:
                    out = {"error": f"unknown tool: {tc.function.name}",
                           "reason": "unknown_tool", "available": sorted(handlers)}
                else:
                    try:
                        out = fn(**args)
                    except TypeError as e:            # a tool error is data, not a crash
                        out = (bad_arguments_error(e, args, schemas.get(tc.function.name))
                               or {"error": f"TypeError: {e}"})
                    except Exception as e:
                        out = {"error": f"{type(e).__name__}: {e}"}
                calls.append({"name": tc.function.name, "input": args, "output": out})
                messages.append({"role": "tool", "tool_call_id": tc.id,
                                 "name": tc.function.name,
                                 "content": json.dumps(out, default=str)})

        ex = getattr(self._build, "execution", None)
        placed = list(getattr(ex, "placed", []) or [])

        # Window-level trajectory record — identical schema to the reference harness (built by the
        # shared evaluation/trajectory.py), so both arms are interchangeable as SFT data. "phase"
        # is always "intraday": the baseline only trades (wants_closed_windows=False).
        self._rec.append_window(
            tools=defs, messages=messages,
            run_id=self._session, turn=turn, model=self._model, provider=self._provider,
            mode=self._mode, phase="intraday", as_of=as_of,
            market_open=observation.market_open,
            harness=self.NAME,
            orders=placed, rationale=rationale, n_tool_calls=len(calls),
            session_date=session_date, intraday_seq=self._intraday_seq)
        self._intraday_seq += 1

        return AgentResult(orders=placed, rationale=rationale, tool_calls=calls,
                           usage={"llm_calls": llm_calls, "wall_s": round(time.time() - t0, 2)},
                           raw={"session_id": self._session or "", "harness": self.NAME,
                                "invocation_id": self._rec.invocation_id})

    # ── trajectory logging ──────────────────────────────────────────────────────
    def _record_call(self, turn, it, resp, msg, tcs, n_input) -> None:
        """One concise line per LLM call, via the shared recorder — same schema as the reference
        harness. The baseline surfaces no chain-of-thought, so reasoning is omitted."""
        self._rec.record_call(
            run_id=self._session, turn=turn, it=it, model=self._model, provider=self._provider,
            finish_reason=getattr(resp.choices[0], "finish_reason", None),
            text=msg.content,
            tool_calls=[{"id": tc.id, "name": tc.function.name,
                         "arguments": tc.function.arguments} for tc in tcs],
            usage=usage_from_response(resp), n_input=n_input)

    # ── helpers ───────────────────────────────────────────────────────────────
    def _hidden_tools(self) -> set[str]:
        """Narrow the tool surface using tool_config.yaml and the run's features.

        Both layers are subtractive. Additional tools require validated contributions;
        this harness contributes none."""
        from sortinostreet.tools.registry import CORE_TOOL_NAMES
        hidden = set(self._features.core_tools_hidden)
        if not self._features.expose_options:
            hidden |= {"get_derivatives", "query_options", "place_option_order"}
        hidden |= set(CORE_TOOL_NAMES) - self._tool_config.resolved_core_tools(set(CORE_TOOL_NAMES))
        return hidden

    def _complete(self, litellm, messages, defs):
        """Retry a model call on any exception with backoff, then propagate the final failure."""
        wire_messages = messages_for_transport(messages)
        last = None
        for i in range(max(1, self._retry)):
            try:
                return litellm.completion(model=self._model, messages=wire_messages, tools=defs,
                                          max_tokens=self._max_tokens,
                                          **({"extra_body": self._extra_body} if self._extra_body else {}),
                                          api_key=self._api_key or None, base_url=self._base_url)
            except Exception as e:
                last = e
                if i == self._retry - 1:
                    break
                log.warning("LLM call failed (attempt %d/%d), retrying: %s", i + 1, self._retry, e)
                time.sleep(0.6 * (2 ** i))
        raise last if last else RuntimeError("LLM call failed")
