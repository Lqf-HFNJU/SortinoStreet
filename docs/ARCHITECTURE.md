# SortinoStreet architecture

The environment controls what an agent can observe, when it can trade and how it is scored. The harness controls how the model uses each decision window.
## Repository layout

```text
SortinoStreet/
├── sortinostreet/              # Python package
│   ├── cli.py                  # Entry point for paper trading and backtests
│   ├── config/                 # Load and validate run settings
│   ├── core/                   # Shared interfaces, data models and observations
│   │   └── session.py          # Trade date, exchange boundaries and decision cadence
│   ├── evaluation/             # Run experiments and evaluate results
│   │   ├── runtime.py          # Build the environment and harness
│   │   ├── runner.py           # Run the decision loop
│   │   ├── recorder.py         # Write traces and the run card
│   │   ├── run_scoring.py      # Reconstruct results from saved records
│   │   ├── exposure.py         # Weight gross exposure by time and verify valuation records
│   │   └── scorer.py           # Compute return, risk and trade metrics
│   ├── harness/                # Agent Harness
│   ├── tools/                  # Tools
│   ├── mcp_bus/                # Serve core tools to external harnesses via MCP
│   ├── isolation/              # Sandbox network policy
│   ├── data/                   # Data
│   │   ├── acquisition/        # Download and validate historical datasets
│   │   ├── macro_news_filter/  # Classify market news with rules or an LLM
│   │   └── providers/          # Serve data available at decision time
│   ├── env/                    # Advance clocks, collect fills and track equity
│   ├── markets/                # Calendars, symbols, trading rules and fees
│   └── brokers/                # Order execution and account balances
│       ├── alpaca_broker.py    # Route paper orders to Alpaca
│       ├── sim_broker.py       # Match backtest orders and update positions
│       └── sim_costs.py        # Track accrued fees and amounts due
├── config/                     # Example run and download YAML files
├── examples/benchmark/         # Research backtest configurations
└── skills/                     # Markdown playbooks for DayWeave
```

## How a run works

1. The [runtime](../sortinostreet/evaluation/runtime.py) builds the clock, market data providers, broker and selected harness from the experiment configuration.
2. At each window, the runner passes a timestamped account observation, recent fills and the available tools to the harness.
3. The harness calls the model and runs its tool requests. Order tools submit orders directly to the broker. The returned `AgentResult` records the decision and usage for the trace.
4. The [recorder](../sortinostreet/evaluation/recorder.py) saves the scored windows and executions. The [scorer](../sortinostreet/evaluation/run_scoring.py) computes performance from the saved records, and the [auditor](../sortinostreet/evaluation/audit.py) checks the results against the run card.

## Harnesses

| Harness | Behavior |
| --- | --- |
| [DayWeave](../sortinostreet/harness/dayweave/agent.py) | Plans before the open, trades intraday and reviews after the close. Supports persistent memory, skills and a Docker sandbox. |
| [Baseline](../sortinostreet/harness/baseline/agent.py) | A basic harness provides only minimal functionality. Select it with `--harness baseline`. |


## Execution and scoring

| Component | Backtest | Paper trading |
| --- | --- | --- |
| Clock | Historical decision grid | Current market time |
| Orders | Simulated against subsequent eligible minute bars | Submitted to an Alpaca paper account, with possible partial fills |
| Equity | Simulated balance and positions after configured fees | Broker account equity, including any unrelated account activity |

The [backtest clock](../sortinostreet/env/sim_clock.py) schedules decisions from the session open. In `trace.jsonl`, `as_of` records the decision time and `valuation_at` records when the account was valued.

## Recovery

- **Backtests** restore the clock, broker, scoring state and harness from the last committed checkpoint. DayWeave restores active notes in the original memory directory, so keep that directory exclusive to the run.
- **Paper runs** keep their deadline and reconcile fills with Alpaca. The runner skips a window already started before interruption because its orders may have reached the broker. If an order receipt is missing, inspect pending requests with `python -m sortinostreet.evaluation.paper_orders results/RUN_ID` and verify the broker record before resolving it.

See the [run guide](QUICKSTART.md#resume-and-results) for resuming a run and exporting its records.

## Add a harness

1. Create `sortinostreet/harness/<name>/agent.py`. Subclass [`Harness`](../sortinostreet/core/contracts.py), register it with `@HARNESS_REGISTRY.register("<name>")` from [the registry](../sortinostreet/core/registry.py), and import the class in the package's `__init__.py` for discovery.
2. Follow the [baseline constructor](../sortinostreet/harness/baseline/agent.py) to accept the build context, logs, tool configuration and mode. Use `parse_params()` to validate any custom `harness.params` and return constructor arguments.
3. Implement `invoke(observation, tools=None, session_id=None, **kwargs)`. Use the supplied tools for market data and order submission, then return an `AgentResult`. Set `wants_closed_windows` to true for planning and review.
4. To add tools, implement `contribute_tools()`. The [tool registry](../sortinostreet/tools/registry.py) rejects duplicate names, disallowed capabilities and caller-supplied timestamps.
5. To add a skill, create `skills/<name>/SKILL.md` using [trading-costs](../skills/trading-costs/SKILL.md) as a template. Set a unique `name`, a short `description` and optional `modes` in the YAML header, then write the steps in Markdown. DayWeave discovers matching skills at startup and exposes them through `load_skill`. If [`tool_config.yaml`](../sortinostreet/harness/dayweave/tool_config.yaml) or `harness.params.features.skills` lists specific skills, include the new name in each list. Custom harnesses can read the same files with [`load_skills(mode=mode)`](../sortinostreet/core/skills.py).
6. Implement `state()` and `restore()` if the harness carries state across checkpoints. Use `manifest()` to record the model and features. Select your implementation with `--harness <name>`.
