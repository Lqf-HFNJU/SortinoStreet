"""Load benchmark settings from CLI arguments, environment variables and YAML.

Explicit CLI values take precedence over environment overrides, followed by
the YAML file and built-in defaults. Providers read credentials directly from
the environment.
"""
from __future__ import annotations

from contextvars import ContextVar
from pathlib import Path

from sortinostreet.resources import resource_path
from typing import Annotated, Any, Literal

import yaml

from sortinostreet.__about__ import APP_NAME
from pydantic import (AfterValidator, BaseModel, ConfigDict, Field, PrivateAttr, field_validator,
                      model_validator)
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from sortinostreet.core.clock import DEFAULT_POST_CLOSE_LAG_MIN, DEFAULT_PRE_OPEN_LEAD_MIN
from sortinostreet.core.registry import ConfigError
from sortinostreet.core.session import RTH_CLOSE_MIN, RTH_OPEN_MIN


class CostConfigModel(BaseModel):
    """Configure enabled trading frictions and a registered cost schedule.

    us_fixed applies Futu retail fees, alpaca_fees applies Alpaca regulatory
    fees, and flat_fee applies a per-trade amount. Paper mode uses the schedule
    for disclosure and previews because broker equity already includes fees."""
    enabled: bool = True            # False scores on raw broker equity.
    model: str = "us_fixed"


class MacroFilterConfig(BaseModel):
    """Classify macro news in paper mode with rules or an LLM.

    The classifier uses MACRO_FILTER_ENDPOINT and MACRO_FILTER_API_KEY
    and falls back to rules on errors. Backtests read stored is_macro tags."""
    method: Literal["rules", "llm"] = "rules"
    model: str = ""                 # litellm/OpenAI-compatible model id (method=='llm' only)


class MemoryConfig(BaseModel):
    """Configure DayWeave's turn notes, daily plan and global memory.

    Runs with the same benchmark_id share a memory directory. Disabling
    memory omits the memory context and the save_memory tool."""
    enabled: bool = True
    benchmark_id: str = "default"
    turn_notes_keep: int = 5        # ring-buffer size for intraday turn notes
    root: str = "memory"            # on-disk root (memory/<benchmark_id>/)


class TradingSessionConfig(BaseModel):
    """Planning and review offsets shared by paper and backtest."""
    model_config = ConfigDict(extra="forbid")

    mode: Literal["regular"] = "regular"
    # Keep the plan on the same New York date and strictly before the opening decision.
    pre_open_lead_min: int = Field(default=DEFAULT_PRE_OPEN_LEAD_MIN, ge=1, le=RTH_OPEN_MIN)
    # At 21:00 the US equity tape rolls to the next trade date.
    post_close_lag_min: int = Field(default=DEFAULT_POST_CLOSE_LAG_MIN, ge=0, lt=21 * 60 - RTH_CLOSE_MIN)

    @field_validator("pre_open_lead_min", "post_close_lag_min", mode="before")
    @classmethod
    def _whole_minutes(cls, value):
        # Environment overrides arrive as strings. Reject bool and floats even
        # when Pydantic could coerce them into an integer.
        if type(value) is int or (isinstance(value, str) and value.isdecimal()):
            return value
        raise ValueError("expected a whole number of minutes")


class BacktestConfig(BaseModel):
    """Select a local dataset and the date range and cadence for replay.

    The downloader in sortinostreet.data.acquisition writes each dataset
    under datasets_root. Empty date bounds leave the corresponding end of
    the stored range unrestricted."""
    dataset: str = "us_equity_example"       # Directory name under datasets_root.
    datasets_root: str = "datasets"
    start_date: str = ""
    end_date: str = ""
    margin_multiplier: float = 4.0           # Buying power multiplier used by SimBroker.
    decision_interval_min: int = Field(default=5, gt=0)  # Matching uses one-minute bars.


class SandboxConfig(BaseModel):
    """Configure the per-run Docker container for DayWeave's run_bash tool.

    Automatic networking follows the run mode. Paper runs can also request
    an isolated sandbox. Backtests always use isolated mode."""
    # The DayWeave harness builds this image from its sandbox/Dockerfile.
    image: str = f"{APP_NAME}-sandbox:latest"
    network_mode: Literal["auto", "open", "isolated"] = "auto"
    llm_allowlist: list[str] = Field(default_factory=list)   # hosts the isolated-mode egress proxy allows (empty -> no egress)
    exec_timeout: int = 120                        # per run_bash call timeout (s)
    host_gateway: str = "172.17.0.1"               # docker0 gateway (isolated-mode proxy)
    enabled: bool = True                           # False => run_bash tool hidden entirely


class LLMConfig(BaseModel):
    """Configure the model, token limits and tool-call budget.

    Use a LiteLLM model ID such as provider/model. Set LLM_API_KEY in the
    environment and optionally set LLM_BASE_URL to use a custom endpoint."""
    model: str = ""                          # LiteLLM ID, e.g. openai/gpt-6-astra
    max_tokens: int = 4096
    prompt_cache: bool = True                # inject cache_control on the fixed prefix (anthropic models)
    max_iters: int = 12                      # max LLM tool-call rounds per decision window (harness loop cap)
    # LiteLLM forwards these server-specific request fields in the request body.
    extra_body: dict = {}


class HarnessFeaturesConfig(BaseModel):
    """Per-run restrictions on a harness's own tools and skills.

    These settings hide existing capabilities without adding information channels.
    Options remain part of the episode definition even when a harness hides their
    tools. Skills have no effect on harnesses that provide none."""
    # "all" | explicit list | [] for none; [] also drops load_skill and the "## Skills" block.
    skills: Literal["all"] | list[str] = "all"
    expose_options: bool = True               # Show option tools when the episode supports them.
    core_tools_hidden: list[str] = Field(default_factory=list)

    @field_validator("skills", mode="before")
    @classmethod
    def _skills_not_a_flag(cls, v):
        return _reject_bool(v, "features.skills")

    def resolved_skills(self, available: set[str]) -> set[str]:
        """Return available skills permitted by the run configuration."""
        return _select(self.skills, available)

    @field_validator("core_tools_hidden")
    @classmethod
    def _known_core_tools(cls, v: list[str]) -> list[str]:
        """Validate tool names so the run card reflects the applied restrictions."""
        from sortinostreet.tools.registry import CORE_TOOL_NAMES
        unknown = sorted(set(v) - set(CORE_TOOL_NAMES))
        if unknown:
            raise ValueError(
                f"features.core_tools_hidden names tools that are not in the core catalog: "
                f"{unknown}. Known: {sorted(CORE_TOOL_NAMES)}")
        return v


class HarnessToolConfig(BaseModel):
    """Tool-surface defaults stored in harness/<name>/tool_config.yaml.

    core_tools selects all core tools or an explicit subset. Additional elicitation
    tools use contribute_tools() and registry validation. Per-run features can
    restrict this surface further. Precedence is run YAML, tool config, then code
    defaults. Unknown fields are rejected."""
    model_config = ConfigDict(extra="forbid")

    core_tools: Literal["all"] | list[str] = "all"
    # The selected skills determine the prompt descriptions and load_skill choices.
    skills: Literal["all"] | list[str] = "all"

    # The harness manifest records the file path and the resolved selections.
    _source_path: str = PrivateAttr(default="")

    @field_validator("skills", mode="before")
    @classmethod
    def _skills_not_a_flag(cls, v):
        return _reject_bool(v, "tool_config skills")

    def resolved_core_tools(self, available: set[str]) -> set[str]:
        """Return the selected core tools available in this episode."""
        return _select(self.core_tools, available)

    def resolved_skills(self, available: set[str]) -> set[str]:
        """Return the selected playbooks available in this run mode."""
        return _select(self.skills, available)


def _select(decl, available: set[str]) -> set[str]:
    """Select all available names or the requested subset."""
    return set(available) if decl == "all" else set(decl) & set(available)


def _reject_bool(v, field: str):
    """Explain the accepted skill selections when a boolean is supplied."""
    if isinstance(v, bool):
        raise ValueError(f"{field} expects `all` for every playbook, "
                         f"`[]` for none, or an explicit list of skill names "
                         f"(got {str(v).lower()})")
    return v


def canonical_harness_name(name: str) -> str:
    """Map harness aliases to the registered name for configuration and checkpoints."""
    if name == "dayweave":
        return "DayWeave"
    return name


def load_harness_tool_config(harness_name: str) -> HarnessToolConfig:
    """Load and validate a harness's packaged tool_config.yaml.

    A harness without a declaration defaults to all available tools and skills."""
    from importlib.resources import files

    if canonical_harness_name(harness_name) == "DayWeave":
        harness_name = "dayweave"
    try:
        res = files(f"sortinostreet.harness.{harness_name}") / "tool_config.yaml"
        raw = res.read_bytes()
    except (ModuleNotFoundError, FileNotFoundError, NotADirectoryError, TypeError):
        return HarnessToolConfig()            # no file shipped -> "all"

    data = yaml.safe_load(raw.decode("utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"harness/{harness_name}/tool_config.yaml must be a mapping, got {type(data).__name__}")
    cfg = HarnessToolConfig(**data)           # extra='forbid' -> a typo raises here

    if cfg.core_tools != "all":
        from sortinostreet.tools.registry import CORE_TOOL_NAMES
        unknown = sorted(set(cfg.core_tools) - set(CORE_TOOL_NAMES))
        if unknown:
            raise ValueError(
                f"harness/{harness_name}/tool_config.yaml lists tools that are not in the core "
                f"catalog: {unknown}. A harness may only select a SUBSET of core tools; new tools "
                f"are added via contribute_tools() and registry validation, never here. "
                f"Known: {sorted(CORE_TOOL_NAMES)}")
    if cfg.skills != "all" and cfg.skills:
        # Validate against all installed playbooks. Mode filtering happens at load time.
        from sortinostreet.core.skills import all_skill_names
        known = all_skill_names()
        unknown = sorted(set(cfg.skills) - known)
        if unknown:
            raise ValueError(
                f"harness/{harness_name}/tool_config.yaml lists skills that do not exist: "
                f"{unknown}. Known: {sorted(known)}")
    cfg._source_path = str(res)
    return cfg


class HarnessSection(BaseModel):
    """Select a harness and pass its parameters to the harness for validation."""
    name: Annotated[str, AfterValidator(canonical_harness_name)] = "DayWeave"
    params: dict[str, Any] = Field(default_factory=dict)

    def sub(self, key: str) -> dict:
        """Return a copy of a parameter section, or an empty mapping if absent."""
        v = self.params.get(key)
        return dict(v) if isinstance(v, dict) else {}

    def with_param(self, key: str, **updates) -> "HarnessSection":
        """A copy with `updates` merged into params[key] — how the CLI applies overrides like
        --model / --no-memory without the benchmark having to know what those keys mean."""
        params = {k: (dict(v) if isinstance(v, dict) else v) for k, v in self.params.items()}
        sub = dict(params.get(key) or {})
        sub.update({k: v for k, v in updates.items() if v is not None})
        params[key] = sub
        return self.model_copy(update={"params": params})


# Settings in harness.params are validated by the selected harness.
_HARNESS_OWNED = ("llm", "memory", "sandbox", "features")


def _reject_harness_owned(data: dict) -> dict:
    if not isinstance(data, dict):
        return data
    stray = [k for k in _HARNESS_OWNED if k in data]
    if not stray:
        return data
    shape = "".join(f"        {k}: {{...}}\n" for k in stray)
    raise ValueError(
        f"config: {', '.join(stray)} belong to the harness, not the benchmark. Move them under:\n"
        f"    harness:\n      name: <arm>\n      params:\n{shape}"
        f"Each arm validates its own params (see <Arm>.parse_params); the benchmark's schema does "
        f"not declare them.")


DEFAULT_CONFIG = resource_path("config", "paper_trading.example.yaml")
# Each settings instance reads its own YAML during construction, even when runs start concurrently.
_CONFIG_PATH = ContextVar("sortinostreet_config_path", default=None)


class Config(BaseSettings):
    # ── three core switches ──────────────────────────────────────────────
    mode: Literal["paper", "backtest"] = "paper"
    market: str = "us_equity"                       # MARKET_PROFILES name / alias
    cost: CostConfigModel = Field(default_factory=CostConfigModel)
    macro_filter: MacroFilterConfig = Field(default_factory=MacroFilterConfig)  # paper macro-news relevance filter

    # Each harness validates its own parameters.
    harness: HarnessSection = Field(default_factory=HarnessSection)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    trading_session: TradingSessionConfig = Field(default_factory=TradingSessionConfig)

    # ── run params (all tunable; defaults are placeholders) ──────────────
    starting_cash: float = 100_000.0
    universe: list[str] = Field(default_factory=list)   # explicit list wins; empty -> universe_file
    universe_file: str = "config/universe_data.yaml"   # curated basket; expanded when universe empty
    tick: str = "5min"
    horizon: str = "5d"
    # The run card records this limit because it affects the evaluation period.
    max_windows: int | None = None
    ignore_market_hours: bool = False   # paper debugging only
    search_backend: str = "duckduckgo"  # SEARCH_REGISTRY name for web_search (""/"none" disables)
    cache_enabled: bool = True          # on-disk data cache (freshness/TTL; paper mode)

    # ── data routing override (empty -> profile's DEFAULT_ROUTING) ───────
    #   {"fundamentals": ["polygon","yfinance"], "news": ["finnhub"]}
    data_overrides: dict[str, list[str]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _reject_harness_owned_toplevel(cls, data):
        return _reject_harness_owned(data)

    model_config = SettingsConfigDict(
        # Example environment override: SORTINOSTREET_MODE=backtest.
        env_prefix=f"{APP_NAME.upper()}_",
        env_nested_delimiter="__",      # <APP_NAME>_COST__ENABLED=false
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ):
        # precedence (first wins): init(=CLI) > env > yaml > code-default
        yaml_source = _YamlSource(settings_cls, _CONFIG_PATH.get())
        return (init_settings, env_settings, yaml_source)


class _YamlSource(PydanticBaseSettingsSource):
    """Loads the structural config from a yaml file (lowest explicit layer)."""

    def __init__(self, settings_cls, path: Path | None):
        super().__init__(settings_cls)
        self._path = path

    def get_field_value(self, field, field_name):  # required abstract; unused
        return None, field_name, False

    def __call__(self) -> dict:
        if self._path is None:
            return {}
        if not self._path.is_file():
            raise ConfigError(f"configuration file does not exist: {self._path}")
        with self._path.open(encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        _reject_unknown_yaml_keys(data, self._path)
        return data


def _section_model(prefix: str):
    """Return the model for a dotted YAML path using field annotations.

    Return None for unknown paths and free-form mappings such as harness.params."""
    model = Config
    for part in [p for p in prefix.split(".") if p]:
        field = getattr(model, "model_fields", {}).get(part)
        if field is None:
            return None
        ann = field.annotation
        # Optional[X] / X | None -> X
        for arg in getattr(ann, "__args__", ()) or ():
            if isinstance(arg, type) and hasattr(arg, "model_fields"):
                ann = arg
                break
        if not (isinstance(ann, type) and hasattr(ann, "model_fields")):
            return None                          # a dict/scalar/list leaf — nothing to validate
        model = ann
    return model


def _reject_unknown_yaml_keys(data, path, _prefix: str = "") -> None:
    """Reject unknown YAML keys recursively and suggest similar settings.

    The environment can contain unrelated keys. YAML files follow the declared
    schema except in free-form mappings such as harness.params."""
    import difflib
    if not isinstance(data, dict):
        return
    model = _section_model(_prefix)
    if model is None:                            # a free-form mapping (fee_schedule, harness.params)
        return
    known = set(getattr(model, "model_fields", {}))
    for key, value in data.items():
        if key not in known:
            hint = difflib.get_close_matches(str(key), sorted(known), n=3, cutoff=0.6)
            where = f"{_prefix}.{key}" if _prefix else key
            raise ConfigError(
                f"{path}: unknown setting {where!r}"
                + (f" — did you mean {' / '.join(hint)}?" if hint else "")
                + f"\n  {_prefix or 'top level'} accepts: {', '.join(sorted(known))}")
        _reject_unknown_yaml_keys(value, path, f"{_prefix}.{key}" if _prefix else str(key))


def load_config(yaml_path: str | Path | None = DEFAULT_CONFIG,
                **cli_overrides) -> Config:
    """Load config with full layering. `cli_overrides` (the highest layer) come
    from argparse; pass only keys the user explicitly set on the command line."""
    token = _CONFIG_PATH.set(Path(yaml_path) if yaml_path is not None else None)
    try:
        return Config(**{k: v for k, v in cli_overrides.items() if v is not None})
    finally:
        _CONFIG_PATH.reset(token)
