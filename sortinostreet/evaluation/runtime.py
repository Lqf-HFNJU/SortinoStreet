"""Build the trading environment and optional harness for the CLI or MCP server."""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from sortinostreet.config.schema import Config
from sortinostreet.core.broker import Broker
from sortinostreet.core.clock import Clock
from sortinostreet.core.cost import CostModel
from sortinostreet.core.environment import TradingEnvironment
from sortinostreet.core.episode import EpisodeSpec
from sortinostreet.core.market_data import MarketData
from sortinostreet.core.models import WindowExecution
from sortinostreet.core.observation import ObservationBuilder
from sortinostreet.core.registry import (
    BROKER_REGISTRY, COST_REGISTRY, HARNESS_REGISTRY, OPTION_REGISTRY, SEARCH_REGISTRY,
    ConfigError,
)
from sortinostreet.core.rules import MarketRules
from sortinostreet.data.providers.live import LiveMarketData
from sortinostreet.env.clock import RealClock
from sortinostreet.env.live import LiveEnvironment
from sortinostreet.core.contracts import Harness
from sortinostreet.markets.calendar import AlpacaCalendar, AlwaysOpenCalendar, MarketCalendar
from sortinostreet.markets.profile import MarketProfile
from sortinostreet.markets.registry import resolve_profile
from sortinostreet.markets.universe import DEFAULT_CATALOG, load_catalog
from sortinostreet.tools.context import BenchContext

import logging
from sortinostreet.__about__ import APP_NAME

log = logging.getLogger(f"{APP_NAME}.runtime")


@dataclass
class Runtime:
    config: Config
    profile: MarketProfile
    broker: Broker
    market_data: MarketData
    clock: Clock
    rules: MarketRules
    cost_model: CostModel | None
    obs_builder: ObservationBuilder
    tool_context: BenchContext
    env: TradingEnvironment
    harness: Harness | None = None        # build_environment leaves this unset.
    episode: EpisodeSpec | None = None   # Resolved settings for scoring and reporting.

def _calendar(name: str) -> MarketCalendar:
    if name == "nyse":
        return AlpacaCalendar()       # Use Alpaca's trading calendar for paper runs.
    return AlwaysOpenCalendar()


def build_harness(config: Config, ctx: BenchContext,
                  conversation_log=None, llmcall_log=None, episode=None) -> Harness:
    """Build the selected harness with its parameters and restricted context."""
    # Discover harness registrations without static dependencies on individual implementations.
    import importlib
    import pkgutil
    import sys
    from sortinostreet import harness
    seen_before = set(HARNESS_REGISTRY.names())
    for _finder, mod_name, _ispkg in pkgutil.iter_modules(harness.__path__):
        if mod_name.startswith("_"):
            continue
        # Registration decorators run only on the first import of each module.
        fresh = f"{harness.__name__}.{mod_name}" not in sys.modules
        importlib.import_module(f"{harness.__name__}.{mod_name}")
        added = set(HARNESS_REGISTRY.names()) - seen_before
        seen_before |= added
        # The base module only re-exports the harness interface.
        if fresh and not added and mod_name != "base":
            log.warning("harness/%s imported but registered no harness — does its __init__.py "
                        "import the module carrying @HARNESS_REGISTRY.register?", mod_name)
    # pkgutil skips a directory with no __init__.py, and `import harness.<dir>` still succeeds.
    for _p in Path(harness.__path__[0]).iterdir():
        if (_p.is_dir() and not _p.name.startswith(("_", "."))
                and _p.name != "__pycache__" and not (_p / "__init__.py").exists()
                and any(_p.glob("*.py"))):
            log.warning("harness/%s/ has .py files but no __init__.py — it is INVISIBLE to "
                        "discovery and will report as 'unknown harness'", _p.name)

    name = config.harness.name or "DayWeave"
    if name not in HARNESS_REGISTRY:
        raise ConfigError(f"unknown harness {name!r}; registered: {HARNESS_REGISTRY.names()}")
    cls = HARNESS_REGISTRY.get(name)
    # Each harness validates its own parameters.
    params = dict(config.harness.params)
    parse = getattr(cls, "parse_params", None)
    kw = parse(params) if callable(parse) else {}
    # Use the benchmark ID to identify this run's sandbox.
    sb_cfg = kw.get("sandbox_cfg")
    if sb_cfg is not None:
        sb_cfg = sb_cfg.model_copy(update={})
        object.__setattr__(sb_cfg, "name",
                           str(params.get("memory", {}).get("benchmark_id") or name or "run"))
        kw["sandbox_cfg"] = sb_cfg
    # Run features can narrow the tool selection declared in tool_config.yaml.
    from sortinostreet.config.schema import load_harness_tool_config
    tool_cfg = load_harness_tool_config(name)
    # Provider access stays in the framework. The harness receives the frozen episode,
    # execution ledger and bound tools, which enforce the observation time boundary.
    from sortinostreet.core.contracts import HarnessBuildContext
    from sortinostreet.isolation.network import network_mode_for
    from sortinostreet.tools.registry import harness_tool_specs
    build = HarnessBuildContext(
        spec=episode,
        session_id=str(params.get("memory", {}).get("benchmark_id") or ""),
        network_mode=network_mode_for(config.mode),
        execution=getattr(ctx, "execution", None),
        optional_tools=tuple(harness_tool_specs(ctx, {"estimate_trade_cost"})),
    )
    return cls(build=build, conversation_log=conversation_log, llmcall_log=llmcall_log,
               tool_config=tool_cfg, mode=config.mode, **kw)


def _parse_run_start(config, market_tz: str) -> "datetime | None":
    """Parse a trailing YYYYMMDD in benchmark_id as midnight in the market timezone.

    Return None when the ID has no valid date suffix."""
    bid = ""
    try:
        bid = config.harness.sub("memory").get("benchmark_id", "") or ""
    except Exception:
        return None
    tail = bid[-8:] if len(bid) >= 8 else ""
    if not (tail.isdigit() and len(tail) == 8):
        return None
    try:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        d = datetime.strptime(tail, "%Y%m%d")
        # Midnight market-local on that date, so weekday counting starts from the right day.
        tz = ZoneInfo(market_tz) if market_tz else timezone.utc
        return d.replace(tzinfo=tz)
    except Exception:
        return None


# Alternate entry point used by programmatic callers.
_build_harness = build_harness


def build_runtime(config: Config, *, conversation_log=None, llmcall_log=None, paper_run_start=None) -> Runtime:
    """Build the environment and attach the configured harness for the CLI."""
    rt = build_environment(config, paper_run_start=paper_run_start)
    harness = build_harness(config, rt.tool_context, episode=rt.episode,
                            conversation_log=conversation_log, llmcall_log=llmcall_log)
    return replace(rt, harness=harness)


def build_environment(config: Config, *, paper_run_start=None) -> Runtime:
    """Build the trading environment without a harness or model.

    The MCP server uses this entry point to provide tools to an external harness."""
    profile = resolve_profile(config.market, config.data_overrides)
    # An explicit list narrows the tradable basket. Keep the instrument
    # classifications from the selected universe file for option eligibility.
    catalog = DEFAULT_CATALOG
    if config.universe_file and (not config.universe or Path(config.universe_file).is_file()):
        catalog = load_catalog(config.universe_file)
    if config.universe:
        universe = list(config.universe)
    elif config.universe_file:
        universe = catalog.symbols()
    else:
        universe = list(profile.default_universe)
    # The selected model supplies fee disclosure and previews in both modes. SimBroker
    # uses a private copy to book simulated fees; paper uses the broker's own balances.
    cost_model = COST_REGISTRY.create(config.cost.model) if config.cost.enabled else None
    from sortinostreet.data.cache import BarsCache, FundamentalsCache, NewsCache
    # A freshness cache is only correct for paper (as_of≈now); backtest reads an as_of-keyed store.
    _paper_cache = config.cache_enabled and config.mode == "paper"
    cache = BarsCache(enabled=_paper_cache)
    news_cache = NewsCache(enabled=_paper_cache)
    fund_cache = FundamentalsCache(enabled=_paper_cache)
    session = config.trading_session
    use_market_hours = not config.ignore_market_hours
    if config.mode == "backtest":
        if not use_market_hours:
            raise ConfigError("Backtests require regular trading hours. Remove --ignore-market-hours.")
        # SimClock walks the decision grid; SimBroker matches on 1-min bars underneath it.
        from sortinostreet.brokers.sim_broker import SimBroker
        from sortinostreet.data.providers.offline import OfflineMarketData
        from sortinostreet.env.sim_clock import SimClock
        store_dir = f"{config.backtest.datasets_root}/{config.backtest.dataset}"
        market_data = OfflineMarketData(store_dir, universe, market_tz=profile.timezone)
        clock = SimClock.from_store(store_dir, universe, start=config.backtest.start_date,
                                    end=config.backtest.end_date, market_tz=profile.timezone,
                                    decision_interval_min=config.backtest.decision_interval_min,
                                    timeframe=market_data.frequency, schedule=market_data.schedule,
                                    premarket_lead_min=session.pre_open_lead_min,
                                    postmarket_lag_min=session.post_close_lag_min)
        # SimBroker owns fee-inclusive cash; paper receives only disclosure/preview below.
        broker = SimBroker(market_data, starting_cash=config.starting_cash,
                           margin_multiplier=config.backtest.margin_multiplier,
                           schedule=market_data.schedule,
                           cost_model=cost_model)
        broker.bind_clock(clock)
        option_data = None
        if profile.option_data:
            from sortinostreet.data.providers.offline import OfflineOptionData
            option_data = OfflineOptionData(store_dir, market_data)
    else:
        broker = BROKER_REGISTRY.create(profile.broker)
        from sortinostreet.data.macro_news_filter import build_macro_filter
        market_data = LiveMarketData(profile.data_routing, profile.name,
                                     market_tz=profile.timezone,
                                     cache=cache, news_cache=news_cache, fund_cache=fund_cache,
                                     macro_filter=build_macro_filter(config.macro_filter))
        # Ignoring market hours makes every tick eligible for a decision.
        cal = _calendar(profile.calendar) if use_market_hours else AlwaysOpenCalendar()
        # A date suffix takes precedence over the saved start when resuming a paper run.
        run_start = _parse_run_start(config, profile.timezone) or paper_run_start
        clock = RealClock(cal, tick=config.tick, horizon=config.horizon,
                          market_tz=profile.timezone,
                          skip_closed=use_market_hours, session_marks=use_market_hours,
                          pre_open_lead_min=session.pre_open_lead_min,
                          post_close_lag_min=session.post_close_lag_min,
                          run_start=run_start)
        option_data = OPTION_REGISTRY.create(profile.option_data) if profile.option_data else None
    import sortinostreet.tools.search  # noqa: F401  (registers search backends)
    search_provider = (SEARCH_REGISTRY.create(config.search_backend)
                       if config.search_backend and config.search_backend != "none" else None)
    # Shared window feedback and fee statistics; broker alone owns account balances.
    execution = WindowExecution()
    obs_builder = ObservationBuilder(broker, clock, universe, profile.currency,
                                     market_tz=profile.timezone, execution=execution)
    # No memory / skills / sandbox: elicitation machinery is owned by the harness that wants it.
    ctx = BenchContext(market_data=market_data, broker=broker, clock=clock,
                       rules=profile.rules, universe=universe, mode=config.mode, catalog=catalog,
                       option_data=option_data, search_provider=search_provider,
                       cost_model=cost_model, execution=execution, market_tz=profile.timezone)
    env = LiveEnvironment(broker, clock, obs_builder, execution, notes="")
    return Runtime(
        config=config, profile=profile, broker=broker, market_data=market_data,
        clock=clock, rules=profile.rules, cost_model=cost_model,
        obs_builder=obs_builder, tool_context=ctx, env=env, harness=None,
        episode=EpisodeSpec.from_config(config, profile, universe, clock,
                                        cost_model=cost_model),
    )
