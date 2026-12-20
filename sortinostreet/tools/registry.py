"""Assemble an episode's tool catalog and validate harness contributions.

build_specs() binds core data, account, and trading tools. Availability follows
the world's option capability and network policy. A harness may further narrow
its offered tools using its own policy.

assemble_tools() validates and merges harness contributions. Contributions may
provide harness facilities such as memory or computation, but market-data access
must remain in core tools behind the as_of gate."""
from __future__ import annotations

import inspect
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable, Sequence

# Reject contributed-tool parameters that let the caller choose observation time.
_TIME_PARAMS = {"as_of", "asof", "when", "t", "ts", "timestamp", "at", "now", "as_at"}

# Tools the BENCHMARK owns: the capability surface every harness sees, identically.
CORE_TOOL_NAMES = frozenset({
    "get_bars", "get_quote", "get_news", "get_fundamentals", "get_macro",
    "get_derivatives", "query_options",
    "get_account_status", "get_universe",
    "place_equity_order", "place_option_order", "cancel_order", "close_position",
    "web_search", "web_fetch",
})

# Elicitation aids: HARNESS-owned, not part of the benchmark's capability surface. Their spec
# TEXT lives in tools/_DEFS (the published wording), but save_memory / load_skill / run_bash are
# implemented in harness/dayweave/{memory,skills,sandbox}/tool.py and handed back through
# contribute_tools().
HARNESS_TOOL_NAMES = frozenset({"save_memory", "load_skill", "run_bash", "estimate_trade_cost"})
# ...of which only this one is IMPLEMENTED core-side (see harness_tool_specs).
BENCH_SUPPLIED_HARNESS_TOOLS = frozenset({"estimate_trade_cost"})

# Which tools reach the network. The episode's network_policy decides whether they exist at
# all — in backtest it is always 'forbidden' (anti-cheat).
_NETWORK_TOOLS = frozenset({"web_search", "web_fetch"})


@dataclass(frozen=True)
class ToolSpec:
    """One tool as the model sees it, plus provenance the run card records."""
    name: str
    description: str
    input_schema: dict                  # JSON Schema for the args object
    handler: Callable[..., dict]        # (**args) -> dict; closed over the context
    origin: str = "core"                # "core" | "harness"
    capabilities: frozenset = field(default_factory=frozenset)   # e.g. {"network"}, {"agent_state"}


class ToolContributionError(ValueError):
    """A harness offered a tool the benchmark refuses to mount."""


def _bind(fn, ctx):
    """Bind fn(ctx, **args) to a tool handler; reject definitions without a core.

    Harness-owned definitions can publish schemas without benchmark implementations
    and must be bound by their harness."""
    if fn is None:
        raise ValueError("this tool has no core implementation in tools._DEFS: it is harness-owned "
                         "and only the owning harness can bind it (contribute_tools).")
    return lambda **kw: fn(ctx, **kw)


def build_specs(bench, *, episode=None, network_allowed: bool | None = None) -> list[ToolSpec]:
    """The CORE catalog bound to `bench` (a BenchContext).

    Network access is decided by the EPISODE's declared policy, not guessed from the mode here:
    EpisodeSpec.network_policy is part of the world contract, so an open-network paper run can
    never be pooled with an isolated one. Falls back to the mode only when no episode is supplied
    (tests, ad-hoc tooling).
    """
    from sortinostreet.tools import _DEFS                       # single source of the spec text

    if network_allowed is None:
        if episode is not None:
            network_allowed = getattr(episode, "network_policy", "forbidden") == "allowed"
        else:
            network_allowed = getattr(bench, "mode", "paper") != "backtest"
    option_ok = getattr(bench, "option_data", None) is not None
    backtest = getattr(episode, "mode", getattr(bench, "mode", "paper")) == "backtest"

    specs: list[ToolSpec] = []
    for name, desc, schema, fn in _DEFS:
        if name not in CORE_TOOL_NAMES:
            continue                              # harness-owned: contributed, not core
        if name in _NETWORK_TOOLS and not network_allowed:
            continue
        if name in {"get_derivatives", "query_options", "place_option_order"} and not option_ok:
            continue
        if name == "get_bars":
            desc += (" The decision timestamp labels the latest observed minute, including its close."
                     if backtest else " During the session, current_minute='included' means the latest bar "
                     "includes trades through this call. If unavailable, check latest_quote or get_quote.")
        if name == "place_equity_order" and backtest:
            desc += " Backtests match orders only during the regular session."
            props = dict(schema["properties"])
            del props["extended_hours"]
            props["time_in_force"] = {
                **props["time_in_force"],
                "description": ("day lasts until the session close. gtc stays open across sessions. "
                                "ioc and fok allow no partial fills. They match only at the next minute's "
                                "open and expire if the price conditions fail or that minute has no bar."),
            }
            schema = {**schema, "properties": props}
        caps = frozenset({"network"}) if name in _NETWORK_TOOLS else frozenset()
        specs.append(ToolSpec(name=name, description=desc, input_schema=schema,
                              handler=_bind(fn, bench), origin="core", capabilities=caps))
    return specs


def harness_tool_specs(ctx, names: Iterable[str] | None = None) -> list[ToolSpec]:
    """Bind benchmark-supplied optional tools selected by a harness.

    Default to BENCH_SUPPLIED_HARNESS_TOOLS. Currently this contains
    estimate_trade_cost, whose wording and fee calculation belong to the benchmark.
    Stateful save_memory, load_skill, and run_bash handlers are bound by the harness;
    requesting them here is an error."""
    from sortinostreet.tools import _DEFS

    want = set(names) if names is not None else set(BENCH_SUPPLIED_HARNESS_TOOLS)
    unbindable = want & (HARNESS_TOOL_NAMES - BENCH_SUPPLIED_HARNESS_TOOLS)
    if unbindable:
        raise ValueError(
            f"{sorted(unbindable)} read harness-private state and cannot be bound to a "
            f"BenchContext — the owning harness binds them in contribute_tools(). This function "
            f"serves only {sorted(BENCH_SUPPLIED_HARNESS_TOOLS)}.")
    out: list[ToolSpec] = []
    for name, desc, schema, fn in _DEFS:
        if name not in HARNESS_TOOL_NAMES or name not in want:
            continue
        out.append(ToolSpec(name=name, description=desc, input_schema=schema,
                            handler=_bind(fn, ctx), origin="harness",
                            capabilities=frozenset({"agent_state"})))
    return out


def assemble_tools(core: Sequence[ToolSpec], contributed: Sequence[ToolSpec] = (), *,
                   allowed_capabilities: Iterable[str] | None = None) -> list[ToolSpec]:
    """Validate + merge. Raises ToolContributionError on any violation — a bad contribution
    fails the run at assembly time, not silently mid-episode."""
    allowed = set(allowed_capabilities) if allowed_capabilities is not None else None
    core_names = {s.name for s in core}
    seen = set(core_names)
    out = list(core)
    for spec in contributed:
        if spec.name in core_names:
            raise ToolContributionError(
                f"contributed tool {spec.name!r} shadows a core tool — the benchmark's data and "
                f"order paths may not be replaced by a harness")
        if spec.name in seen:
            raise ToolContributionError(f"duplicate contributed tool {spec.name!r}")
        try:
            params = list(inspect.signature(spec.handler).parameters)
        except (TypeError, ValueError):
            params = []
        bad = [p for p in params if p.lower() in _TIME_PARAMS]
        if bad:
            raise ToolContributionError(
                f"contributed tool {spec.name!r} accepts a caller-supplied time {bad!r}; every "
                f"tool must read the clock itself (as_of is the lookahead boundary)")
        for prop in (spec.input_schema or {}).get("properties", {}) or {}:
            if prop.lower() in _TIME_PARAMS:
                raise ToolContributionError(
                    f"contributed tool {spec.name!r} exposes a time parameter {prop!r} to the model")
        if allowed is not None and not set(spec.capabilities) <= allowed:
            raise ToolContributionError(
                f"contributed tool {spec.name!r} declares capabilities "
                f"{sorted(set(spec.capabilities) - allowed)} the episode does not allow")
        seen.add(spec.name)
        out.append(replace(spec, origin="harness"))
    return _in_defs_order(out)


def _in_defs_order(specs: Sequence[ToolSpec]) -> list[ToolSpec]:
    """Return `specs` in the canonical _DEFS order, whatever order they were merged in.

    The tool-definition ARRAY is part of the exact prompt sent to the LLM every window
    (position biases tool selection, and for anthropic/* models it sits inside the cached
    prefix) and is recorded verbatim in the per-window SFT trace — so its order is
    agent-observable and provenance-bearing, and _DEFS is its single source. Re-keying by each
    tool's _DEFS position holds for ANY subset (phase-filtered or network-gated). Python's sort
    is stable, so anything not in _DEFS keeps its relative position at the tail.
    """
    from sortinostreet.tools import _DEFS

    order = {row[0]: i for i, row in enumerate(_DEFS)}
    tail = len(order)
    return sorted(specs, key=lambda s: order.get(s.name, tail))


def catalog_summary(specs: Sequence[ToolSpec]) -> dict:
    """Provenance for the run card: which tools existed, and who supplied each."""
    return {
        "core": sorted(s.name for s in specs if s.origin == "core"),
        "harness": sorted(s.name for s in specs if s.origin != "core"),
    }
