"""Harness interfaces and capability boundaries.

HarnessBuildContext supplies frozen episode facts, harness parameters, logging,
and the current execution ledger. It excludes clocks, brokers, market-data
providers, and BenchContext, so market access remains behind time-gated tools.

The framework assembles tools and passes them to invoke() and on_episode_end().
Harness additions use contribute_tools() and tools.registry.assemble_tools(),
which rejects core-tool shadowing, caller-supplied time, and disallowed capabilities.
Optional benchmark tools arrive pre-bound in HarnessBuildContext.optional_tools."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from sortinostreet.core.episode import EpisodeSpec
from sortinostreet.core.models import Observation, OrderIntent, WindowExecution


def parse_tool_arguments(raw, tool_name: str):
    """Parse a tool-call arguments string into (args, error); exactly one is None.

    Arguments must encode a JSON object. Malformed or missing arguments produce an
    error instead of invoking a tool with substituted defaults."""
    import json
    # ``arguments`` is a JSON object encoded as a string. A missing/empty value is
    # a model error, even when the tool has no required parameters; only the model's
    # explicit "{}" requests an empty call. Never repair output or supply defaults.
    if not isinstance(raw, str):
        detail = f"arguments must be a JSON string, got {type(raw).__name__}"
    else:
        def reject_constant(value):
            raise ValueError(f"{value} is not a valid JSON value")
        try:
            args = json.loads(raw, parse_constant=reject_constant)
        except ValueError as e:
            detail = str(e)
        else:
            if isinstance(args, dict):
                return args, None
            detail = f"top-level value must be a JSON object, got {type(args).__name__}"
    return None, {
        "error": f"your tool-call arguments were not valid JSON — NOTHING was executed for {tool_name}",
        "reason": "malformed_arguments", "detail": detail, "received": str(raw)[:300],
        "fix": ('re-send the call with valid JSON. String and enum values need quotes: '
                '{"view": "orders"}, not {"view": orders}.'),
    }


def bad_arguments_error(exc: TypeError, args: dict, schema=None):
    """Describe a parameter-binding TypeError using the supplied tool schema.

    Return None for TypeErrors raised inside the tool. Accepted parameter names come
    from the schema rather than a wrapper handler signature."""
    msg = str(exc)
    if "argument" not in msg and "parameter" not in msg:
        return None
    props = ((schema or {}).get("properties") or {})
    out = {"error": f"wrong parameters for this tool: {msg}", "reason": "bad_arguments",
           "given": sorted(args or {}),
           "fix": "re-send using exactly these parameter names (check the spelling)."}
    if props:
        out["accepts"] = sorted(props)
        out["required"] = sorted((schema or {}).get("required") or [])
        unknown = sorted(set(args or {}) - set(props))
        if unknown:
            out["not_a_parameter"] = unknown
    return out


def manifest_rel_path(path: str | None) -> str | None:
    """Return up to the last three path segments for a run-card file reference.

    Use the relative tail, such as harness/dayweave/tool_config.yaml, to identify the
    file without including machine-specific checkout directories. Return None for
    an absent path."""
    if not path:
        return None
    parts = str(path).replace("\\", "/").split("/")
    return "/".join(parts[-3:]) if len(parts) >= 3 else "/".join(parts)


@dataclass
class AgentResult:
    """What one decision window produced.

    `orders` is NOT an execution path: the order TOOLS already sent them to the broker during the
    window and env.step ignores the actions it is handed — the recorder only echoes them into the
    trace. `usage` is the compute accounting the run card reports; the benchmark MEASURES effort
    rather than capping it.
    """
    orders: list[OrderIntent] = field(default_factory=list)
    rationale: str = ""                                   # agent's stated reasoning (recorded)
    tool_calls: list[dict] = field(default_factory=list)  # for audit/observability
    usage: dict = field(default_factory=dict)             # llm_calls / tokens / wall_s / ...
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class HarnessManifest:
    """Harness configuration and declared capabilities recorded with run metrics.

    The recorder also tracks the assembled tools, usage, and isolation settings."""
    name: str
    model: str = ""
    endpoint_host: str = ""
    prompt: str = ""                              # the run card records its length only
    features: tuple[str, ...] = ()                # e.g. ("memory", "skills", "phases")
    params: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class HarnessBuildContext:
    """Construction context containing published facts and permitted harness facilities.

    Clock, broker, and market-data objects are excluded. Additional market facts
    belong in Observation or EpisodeSpec."""
    # Use explicit types for construction facilities. EpisodeSpec contains frozen
    # facts and may be absent when constructing a harness without an episode.
    spec: EpisodeSpec | None = None               # frozen facts about the world
    params: Mapping[str, Any] = field(default_factory=dict)   # opaque to the benchmark
    session_id: str = ""
    run_dir: Path | None = None                   # results/<run_id>/harness/
    network_mode: str = "isolated"                # resolved by core from the episode policy
    open_log: Callable[[str], Any] | None = None  # name -> jsonl writer, under run_dir
    # The current window execution ledger records completed tool submissions.
    execution: WindowExecution | None = None
    # Benchmark-provided, harness-OPTIONAL tools, pre-bound (binding needs the world). Sequence[Any]
    # because `tools` sits ABOVE core in the layering: core cannot import ToolSpec.
    optional_tools: Sequence[Any] = ()


class Harness(ABC):
    """Harness interface invoked by the evaluation framework.

    Only invoke() is abstract; optional lifecycle and state hooks have defaults."""

    @abstractmethod
    def invoke(self, observation: Observation, tools=None, session_id: str | None = None,
               **kwargs) -> AgentResult:
        """Run a decision window using the framework-assembled tool surface.

        Observation supplies time and session facts. Harnesses derive their own phases
        from mark_kind and session_date. Extra keyword arguments are accepted by individual
        harnesses and do not extend this interface contract."""

    # ── optional hooks (all defaulted) ────────────────────────────────────────
    def contribute_tools(self) -> Sequence:
        """Harness-owned tools to merge into the core catalog (validated by
        tools.registry.assemble_tools). Default: none."""
        return []

    def on_episode_start(self, spec, session_id: str) -> None:
        return None

    def on_episode_end(self, observation: Observation | None = None, tools=None) -> None:
        """End-of-episode hook. `tools` is the SAME assembled surface invoke() gets, so a harness
        that runs a final pass here never assembles one itself: the framework supplies the surface
        on every path that leads to an LLM call."""
        return None

    @property
    def wants_closed_windows(self) -> bool:
        """True if this harness wants to be invoked at non-trading marks (pre-open /
        post-close) too — e.g. to plan or reflect. Default False: a baseline only trades."""
        return False

    def state(self) -> dict:
        """Return opaque checkpoint state needed by subsequent invocations.

        The framework stores this without interpreting it. Return an empty dictionary
        when no state must survive a process restart."""
        return {}

    def validate_restore(self, state: dict) -> None:
        """Check resume compatibility before the CLI changes any recorded run state."""
        return None

    def restore(self, state: dict) -> None:
        """Take back what state() produced. Called with `{}` when there was nothing to store."""
        return None

    def manifest(self) -> HarnessManifest:
        return HarnessManifest(name=type(self).__name__)

    def close(self) -> None:
        """Release anything the harness started (sandbox container, log files)."""
        return None
