# Quick Start

After [installation](../README.md#installation), run the commands from the repository root. Set `LLM_API_KEY` in `.env` for your model provider. If you use a gateway, also set `LLM_BASE_URL`.

DayWeave uses the Responses API for `openai/gpt-6-astra`. To use another model, pass its LiteLLM ID to `--model` and make sure it supports tool calls.

Use a fresh `--benchmark-id` for each independent run with persistent memory.

## Paper trading

Add `ALPACA_API_KEY` and `ALPACA_SECRET_KEY` from an Alpaca **paper account** to `.env` and keep `ALPACA_PAPER=true`. Paper trading uses live data, so you can skip the historical download.

[Set up the Docker sandbox](#docker-sandbox) before starting. The [paper example](../config/paper_trading.example.yaml) enables `run_bash` with `network_mode: isolated`. The shell runs offline while the framework connects to Alpaca and the model provider outside the container.

```bash
sortinostreet --config config/paper_trading.example.yaml \
  --model openai/gpt-6-astra --benchmark-id paper-trial-1
```

The example schedules decisions every 20 minutes during market hours (`tick`) over a 24-hour period (`horizon`). Outside market hours the process may wait. Use a separate paper account for each independent agent.

## Small backtest

[Prepare the small dataset](DATA.md) first. The [three-session example](../config/backtest.small.yaml) trades QCOM, QQQ and QCOM options on December 16–18, 2026. It runs without Docker or persistent memory.

```bash
sortinostreet --config config/backtest.small.yaml --model openai/gpt-6-astra
```

## Research backtests

[Prepare the matching dataset](DATA.md) for [March–August](../examples/benchmark/march-august.yaml) or [September–October](../examples/benchmark/september-october.yaml). Both configurations enable `run_bash`, so [set up the Docker sandbox](#docker-sandbox) before starting.

Both research configurations request up to 32,768 output tokens per call. If your model has a lower limit, reduce `harness.params.llm.max_tokens` in a copy of the YAML file.

Set `STUDY` to `march-august` or `september-october`.

```bash
STUDY=september-october
sortinostreet --config "examples/benchmark/$STUDY.yaml" \
  --model openai/gpt-6-astra --benchmark-id "$STUDY-trial-1"
```

For the frequency comparison, set `backtest.decision_interval_min` to 20, 60, 120 or 390 in a copy of the March–August YAML and pass that file to `--config`.

## Planning and review times

> **We strongly recommend limiting intraday trading to regular hours (09:30–16:00 ET).** Some US stocks can trade up to 23 hours a day, but lower liquidity outside regular hours can leave gaps in the minute bars returned by market data APIs.

In both modes, DayWeave plans 15 minutes before the open and reviews 5 minutes after the close by default. To plan at 08:30 ET and review at 16:30 ET on a full trading day, set these values in your run YAML.

```yaml
trading_session:
  mode: regular
  pre_open_lead_min: 60
  post_close_lag_min: 30
```

Use whole minutes, 1–570 before the open and 0–299 after the close. A lag of 0 schedules review at the close. You can override either value with `--pre-open-lead-min` or `--post-close-lag-min`.

DayWeave hides trading tools during planning and review. Both windows follow the exchange calendar, including early closes.

Backtests fill orders only during regular hours and value the account at the close, regardless of review time. For paper trading, start before planning and set `horizon` to extend past the review.

## Docker sandbox

Start Docker and build the DayWeave image once from the repository root.

```bash
docker build -t sortinostreet-sandbox:latest sortinostreet/harness/dayweave/sandbox
```

Keep Docker running. DayWeave starts a container on the first `run_bash` call and reuses it for the run. If the container fails to start, the tool returns an error. Commands never run on the host.

## Resume and results

Use the `RUN_ID` printed at startup to find metrics in `results/RUN_ID/run_card.json` and scored decisions in `results/RUN_ID/trace.jsonl`.

Average gross exposure uses regular-session minute valuations, split at fills in paper trading. The run saves these intervals in `valuations.parquet`. If records are incomplete, the run card reports the reason under `metric_observations.valuations`.

Recompute the metrics offline with `sortinostreet-evaluate results/RUN_ID`.

To resume an interrupted run, repeat its command with `--resume RUN_ID`. Keep the same working directory, configuration, model, memory ID and dataset or paper account. See [how recovery works](ARCHITECTURE.md#recovery).

## Export a run

Export the saved records to JSON and create an offline HTML viewer. This step requires no model or broker credentials.

```bash
sortinostreet-export-run results/RUN_ID \
  --output exports/RUN_ID.json --html exports/RUN_ID.html
```

Omit `--html exports/RUN_ID.html` for JSON only. 
