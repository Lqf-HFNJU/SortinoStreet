"""CLI entry point. Command name comes from __about__.

Loads layered config (yaml/env), applies CLI overrides on top (CLI > env > yaml > default,
with nested fields like llm.model merged rather than clobbered), builds the runtime, and runs
the decision loop to a run card.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import logging
import sys
from pathlib import Path

from pydantic import ValidationError

from sortinostreet.__about__ import APP_NAME, DISPLAY_NAME, __version__
from sortinostreet.config.schema import DEFAULT_CONFIG, canonical_harness_name, load_config
from sortinostreet.core.registry import ConfigError

log = logging.getLogger(f"{APP_NAME}.cli")


def _reserve_run_id(results_root: str | Path, base: str) -> str:
    """Claim a fresh results directory before any run artifacts are opened."""
    root = Path(results_root)
    root.mkdir(parents=True, exist_ok=True)
    run_id, n = base, 1
    while True:
        try:
            (root / run_id).mkdir()
        except FileExistsError:
            n += 1
            run_id = f"{base}-{n}"
        else:
            return run_id


def _assemble_tools(runtime):
    """Assemble benchmark and harness tools within the episode's capabilities."""
    from sortinostreet.tools.registry import assemble_tools, build_specs
    core = build_specs(runtime.tool_context, episode=runtime.episode)
    # Contribution errors invalidate the configured harness and must propagate.
    contributed = list(runtime.harness.contribute_tools())
    return assemble_tools(core, contributed,
                          allowed_capabilities=(runtime.episode.allowed_capabilities
                                                if runtime.episode is not None else None))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=APP_NAME, description=f"{DISPLAY_NAME} — LLM trading benchmark")
    p.add_argument("--version", action="version", version=f"{DISPLAY_NAME} {__version__}")
    p.add_argument("--config", default=DEFAULT_CONFIG, help="experiment YAML (defaults to the bundled configuration)")
    p.add_argument("--env", default=".env",
                   help="path to the .env secrets file (per-agent: point each agent at its own "
                        ".env to isolate broker/LLM keys → independent accounts)")
    p.add_argument("--mode", choices=["paper", "backtest"])
    p.add_argument("--dataset", help="backtest dataset name under datasets/ (mode=backtest)")
    p.add_argument("--list-datasets", action="store_true", help="list available backtest datasets and exit")
    p.add_argument("--market")
    # Harness names are resolved by the registry.
    p.add_argument("--harness", metavar="NAME", type=canonical_harness_name,
                   help="harness arm: DayWeave (full agent, default) | baseline (ReAct floor). "
                        "Any registered harness/<name>/ works.")
    p.add_argument("--model", help="tested LLM id (overrides llm.model)")
    p.add_argument("--tick")
    p.add_argument("--horizon")
    p.add_argument("--pre-open-lead-min", type=int, metavar="MIN",
                   help="minutes before the regular open for planning (1–570)")
    p.add_argument("--post-close-lag-min", type=int, metavar="MIN",
                   help="minutes after the regular close for review (0–299)")
    p.add_argument("--ignore-market-hours", action="store_true",
                   help="paper debugging only: tick on cadence even when the market is closed")
    p.add_argument("--no-cost", action="store_true", help="disable the cost overlay")
    p.add_argument("--benchmark-id", help="long-horizon memory id (runs sharing it share global memory)")
    p.add_argument("--no-memory", action="store_true", help="disable layered agent memory")
    p.add_argument("--memory-keep", type=int, help="intraday turn-note ring-buffer size")
    p.add_argument("--max-windows", type=int, help="stop after N decision windows")
    p.add_argument("--results", default="results", help="output root for run cards")
    p.add_argument("--no-audit", action="store_true",
                   help="skip the post-run self-audit (evaluation.audit.verify_run). The audit "
                        "re-derives the metrics from the trace; skipping it means the run's own "
                        "numbers go unchecked")
    p.add_argument("--resume", metavar="RUN_ID",
                   help="continue an interrupted run under its original ID: backtest from its checkpoint, "
                        "paper from the current market time and original Alpaca paper account")
    p.add_argument("--checkpoint-every", type=int, default=1,
                   help="write a backtest checkpoint every N intraday windows (default 1)")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_datasets:
        from sortinostreet.data.store import list_datasets
        ds = list_datasets()
        if not ds:
            print("no datasets found under datasets/")
        for d in ds:
            print(f"  {d['name']}: {d['start']}→{d['end']} {d['frequency']} "
                  f"{len(d['universe'])} symbols, {d['n_files']} files")
        return 0

    from sortinostreet.config.dotenv import load_env_file
    load_env_file(args.env)                      # secrets -> os.environ (before broker/loaders read)

    # Pass only explicit overrides through the layered loader so each field
    # is validated and its sibling can still come from the environment or YAML.
    session = {key: value for key, value in (
        ("pre_open_lead_min", args.pre_open_lead_min),
        ("post_close_lag_min", args.post_close_lag_min),
    ) if value is not None}
    try:
        cfg = load_config(args.config, trading_session=session or None)
    except (ConfigError, ValidationError) as exc:
        parser.error(str(exc))
    updates: dict = {}
    if args.mode:
        updates["mode"] = args.mode
    if args.market:
        updates["market"] = args.market
    hsect = cfg.harness
    if args.harness:
        hsect = hsect.model_copy(update={"name": args.harness})
    if args.tick:
        updates["tick"] = args.tick
    if args.horizon:
        updates["horizon"] = args.horizon
    if args.max_windows is not None:
        updates["max_windows"] = args.max_windows
    if args.ignore_market_hours:
        updates["ignore_market_hours"] = True
    if args.no_cost:
        updates["cost"] = cfg.cost.model_copy(update={"enabled": False})
    # Merge harness overrides without replacing sibling configuration fields.
    if args.benchmark_id or args.no_memory or args.memory_keep is not None:
        hsect = hsect.with_param("memory",
                                 benchmark_id=args.benchmark_id,
                                 enabled=False if args.no_memory else None,
                                 turn_notes_keep=args.memory_keep)
    if args.model:
        hsect = hsect.with_param("llm", model=args.model)
    if hsect is not cfg.harness:
        updates["harness"] = hsect
    if args.dataset:                            # backtest dataset by name (datasets/<name>/)
        updates["backtest"] = cfg.backtest.model_copy(update={"dataset": args.dataset})
    cfg = cfg.model_copy(update=updates)        # CLI is the top layer
    if cfg.mode == "backtest" and cfg.ignore_market_hours:
        print(f"[{APP_NAME}] --ignore-market-hours is for paper debugging only. "
              "Backtests require regular trading hours.", file=sys.stderr)
        return 2

    with ExitStack() as resources:
        return _run(args, cfg, resources)


def _run(args, cfg, resources) -> int:
    # imports here so --help / --version don't pay heavy import cost
    from datetime import datetime

    from sortinostreet.evaluation import runner
    from sortinostreet.evaluation.recorder import Recorder
    from sortinostreet.evaluation.runlog import (
        make_slug, open_conversation_log, open_llmcall_log, setup_file_logging,
    )
    from sortinostreet.evaluation.runtime import build_runtime

    from sortinostreet.evaluation.checkpoint import (
        backtest_run_lock, checkpoint_path, load_checkpoint, save_checkpoint,
    )

    # ── resume path: reattach to a crashed run, or start fresh ──
    resume_state = None
    paper_card = None
    paper_start = None
    if args.resume is not None and (args.resume in ("", ".", "..") or Path(args.resume).name != args.resume):
        print(f"[{APP_NAME}] --resume expects a run directory name", file=sys.stderr)
        return 2
    if args.resume:
        run_id = args.resume
    else:
        base = datetime.now().strftime("%Y%m%d_%H%M%S")
        run_id = _reserve_run_id(args.results, base)
        if run_id != base:
            print(f"[{APP_NAME}] results/{base}/ exists (a run started this second) — using {run_id}")
    directory = Path(args.results) / run_id
    if cfg.mode == "backtest":
        try:
            resources.enter_context(backtest_run_lock(directory))
        except (FileNotFoundError, NotADirectoryError):
            print(f"[{APP_NAME}] no checkpoint at {directory / 'checkpoint.json'}", file=sys.stderr)
            return 2
        except BlockingIOError:
            print(f"[{APP_NAME}] backtest run {run_id} is already in use", file=sys.stderr)
            return 2

    if args.resume and cfg.mode == "paper":
        from sortinostreet.evaluation.paper_progress import PaperProgress
        try:
            paper_card = Recorder.validate_paper_resume(directory, cfg)
            paper_start = PaperProgress(directory).start
            if paper_start is None:
                # A crash can interrupt startup after the run card is committed.
                from sortinostreet.env.timeutil import parse_duration
                deadline = datetime.fromisoformat(paper_card["scoring"]["execution_deadline"])
                paper_start = deadline - parse_duration(cfg.horizon)
            if paper_start.utcoffset() is None:
                raise ValueError("paper run start is missing its UTC offset")
        except (ValueError, KeyError, TypeError, OSError) as exc:
            print(f"[{APP_NAME}] cannot resume run {run_id}: {exc}", file=sys.stderr)
            return 2
    elif args.resume:
        ckpt = load_checkpoint(checkpoint_path(args.results, run_id))
        if ckpt is None:
            print(f"[{APP_NAME}] no checkpoint at results/{run_id}/checkpoint.json", file=sys.stderr)
            return 2
        try:
            Recorder.validate_resume(directory, checkpoint_state=ckpt, expected_config=cfg)
        except ValueError as exc:
            print(f"[{APP_NAME}] cannot resume run {run_id}: {exc}", file=sys.stderr)
            return 2
        resume_state = ckpt

    model = cfg.harness.sub("llm").get("model") or "default"
    slug = make_slug(APP_NAME, model, cfg.mode, run_id)
    if cfg.mode != "paper":
        log_path = setup_file_logging(slug)
    conv = open_conversation_log(slug)      # window-level SFT trajectories
    calls = open_llmcall_log(slug)          # per-LLM-call concise records

    resources.callback(conv.close)
    resources.callback(calls.close)
    runtime_args = {"paper_run_start": paper_start} if paper_start is not None else {}
    runtime = build_runtime(cfg, conversation_log=conv, llmcall_log=calls, **runtime_args)
    resources.callback(runtime.harness.close)
    tools = _assemble_tools(runtime)
    recorder = Recorder(args.results)
    paper_state = None
    progress = None
    paper_orders = None
    if cfg.mode == "paper":
        from sortinostreet.evaluation.paper_fills import PaperFillJournal
        from sortinostreet.evaluation.paper_orders import PaperReconciliationError
        from sortinostreet.evaluation.paper_progress import PaperProgress
        try:
            identity = runtime.broker.execution_identity()
            if not identity.startswith("alpaca:paper:"):
                raise ValueError("paper execution recovery requires an Alpaca paper account")
            journal = PaperFillJournal(
                args.results, account_identity=identity,
                benchmark_id=cfg.harness.sub("memory").get("benchmark_id") or run_id,
                since=runtime.clock.now(), run_id=run_id,
                resume_scope=paper_card["execution_scope"] if paper_card else None)
            resources.callback(journal.close)
            if paper_card and journal.since != datetime.fromisoformat(paper_card["execution_history_since"]):
                raise ValueError("paper fill journal start differs from the run card")
            # Re-read state after acquiring the account/trial lock: a different process
            # could have completed the run between the initial identity check and now.
            if paper_card:
                paper_card = Recorder.validate_paper_resume(directory, cfg)
                Recorder.validate_paper_agent(paper_card, runtime.harness, runtime.episode)
            progress = PaperProgress(directory)
            journal.recover_writes()
            runtime.env.bind_paper_fill_journal(journal)
            from sortinostreet.evaluation.resume import open_paper_order_book, paper_resume_records
            saved = paper_resume_records(directory, paper_card) if paper_card else None
            try:
                paper_orders = open_paper_order_book(directory, runtime, identity, saved=saved)
            except PaperReconciliationError:
                if paper_card is not None:
                    recorder.mark_pending_paper_receipt(paper_card)
                raise
            if paper_card:
                paper_state = recorder.resume_paper(cfg, run_id=run_id, journal=journal, saved=saved,
                                                    paper_orders=paper_orders, episode=runtime.episode,
                                                    harness=runtime.harness, tools=tools)
                progress.restore(runtime.clock, runtime.harness, paper_state, conv.path, calls.path)
                print(f"[{APP_NAME}] RESUMING paper run {run_id} at current market time, "
                      f"next scored window {paper_state['turn']}")
            else:
                recorder.start(cfg, runtime.profile, run_id=run_id, paper_journal=journal,
                               paper_orders=paper_orders, episode=runtime.episode,
                               harness=runtime.harness, tools=tools)
                progress.start_run(runtime.clock)
            log_path = setup_file_logging(slug)
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"[{APP_NAME}] cannot {'resume' if paper_card else 'start'} paper run {run_id}: {exc}",
                  file=sys.stderr)
            return 2
    elif resume_state is not None:
        # Harness state can only be restored by the same harness implementation.
        ck_h = resume_state.get("harness_name")
        if ck_h is not None and canonical_harness_name(ck_h) != (cfg.harness.name or "DayWeave"):
            print(f"[{APP_NAME}] HARNESS changed since the checkpoint ({ck_h!r} -> "
                  f"{cfg.harness.name!r}) — cannot resume: its stored state belongs to the other "
                  f"harness.", file=sys.stderr)
            return 2
        try:
            # Validate into this new in-memory runtime before opening an existing run for
            # writes. Fee models, daily accrual and account state must all agree. The
            # decision loop's later restore is idempotent.
            runner._restore_all(runtime.env, resume_state)
            import math
            if not math.isclose(runtime.broker.get_account().equity,
                                resume_state["env"]["prev_equity"], rel_tol=0., abs_tol=1e-6):
                raise ValueError("restored broker equity disagrees with the checkpoint baseline")
            terminal = resume_state.get("terminal")
            if terminal is not None:
                if not math.isclose(runtime.broker.get_account().equity,
                                    terminal["net_equity"], rel_tol=0., abs_tol=1e-6):
                    raise ValueError("restored broker equity disagrees with terminal accounting")
            else:
                runtime.harness.validate_restore(resume_state.get("harness", {}))
        except (ValueError, TypeError, RuntimeError, KeyError) as exc:
            print(f"[{APP_NAME}] cannot resume run {run_id}: {exc}", file=sys.stderr)
            return 2
        resume_turn = int(resume_state.get("turn", 0))
        recorder.resume(cfg, runtime.profile, run_id=run_id, up_to_turn=resume_turn,
                        episode=runtime.episode, harness=runtime.harness, tools=tools,
                        checkpoint_state=resume_state)
        print(f"[{APP_NAME}] RESUMING run {run_id} from window {resume_turn}")
    else:
        recorder.start(cfg, runtime.profile, run_id=run_id,
                       episode=runtime.episode, harness=runtime.harness, tools=tools)
    print(f"[{APP_NAME}] run {run_id}: mode={cfg.mode} market={cfg.market} "
          f"harness={cfg.harness.name} model={cfg.harness.sub('llm').get('model') or '(default)'} "
          f"cost={'on' if cfg.cost.enabled else 'off'}")
    print(f"[{APP_NAME}] log:           {log_path}")
    print(f"[{APP_NAME}] conversations: {conv.path}  (window SFT trajectories)")
    print(f"[{APP_NAME}] llm_calls:     {calls.path}  (per-call detail)", flush=True)

    # checkpoint writer: snapshots clock+broker+env state plus the runner's loop_state
    # (turn + harness state) atomically at each checkpoint. Backtest only — paper is
    # real-time, with no replay to resume into.
    _ckpt_path = checkpoint_path(args.results, run_id)
    def _checkpoint_cb(loop_state: dict) -> None:
        if cfg.mode != "backtest":
            return
        force = bool(loop_state.get("force_checkpoint") or loop_state.get("terminal"))
        try:
            state = {
                "schema": 1, "run_id": run_id,
                "harness_name": cfg.harness.name or "DayWeave",
                **loop_state,
                "scoring": recorder.scoring_state(),
                "clock": runtime.env.clock.state() if hasattr(runtime.env.clock, "state") else {},
                "broker": runtime.env._broker.state() if hasattr(runtime.env._broker, "state") else {},
                "env": runtime.env.state() if hasattr(runtime.env, "state") else {},
            }
            recorder.flush_records(durable=True)
            save_checkpoint(_ckpt_path, state)
        except Exception as e:               # a checkpoint failure must NOT kill the run
            if force:
                # A completed card cannot claim that settled fees have a recoverable terminal
                # checkpoint when the only durable state still predates the final cash debit.
                raise RuntimeError("required initial/terminal checkpoint could not be saved") from e
            log.warning("checkpoint write failed at turn %s: %s", loop_state.get("turn"), e)

    # Both modes score daily returns using trading sessions per year.
    from sortinostreet.core.episode import periods_per_year
    ppy = periods_per_year()

    # Signals close the run card while preserving the last completed checkpoint;
    # a signal may interrupt a tool call or settlement before a window is durable.
    import signal

    def _on_signal(signum, frame):
        if cfg.mode == "backtest":
            log.warning("caught signal %s — preserving the last complete checkpoint; "
                        "resume with --resume %s", signum, run_id)
            print(f"\n[{APP_NAME}] signal {signum}: last complete checkpoint preserved "
                  f"→ resume with --resume {run_id}", flush=True)
        try:
            recorder.mark_stopped(reason=f"signal {signum}")
            log.warning("caught signal %s — run card closed as stopped", signum)
            if cfg.mode != "backtest":
                print(f"\n[{APP_NAME}] paper run stopped; resume with --resume {run_id}", flush=True)
        except Exception as e:
            log.error("could not close run card on signal: %s", e)
        raise KeyboardInterrupt

    for _sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(_sig, _on_signal)
        except (ValueError, OSError):
            pass                        # not in main thread (e.g. under a test runner) — skip

    try:
        # The shared loop supplies session observations; the harness schedules its phases.
        card = runner.run_episode(
            runtime.harness, runtime.env, recorder,
            session_id=run_id,
            tools=tools,
            episode=runtime.episode,
            obs_builder=runtime.obs_builder,
            max_windows=cfg.max_windows,
            periods_per_year=ppy,
            checkpoint_cb=_checkpoint_cb if cfg.mode == "backtest" else None,
            checkpoint_every=args.checkpoint_every,
            resume_state=resume_state,
            paper_resume=paper_state, paper_progress=progress, paper_orders=paper_orders,
        )
    except Exception as exc:
        recorder.mark_stopped(reason=f"runtime error: {type(exc).__name__}")
        raise
    print(f"[{APP_NAME}] run card: {recorder.run_dir / 'run_card.json'}")
    print(f"[{APP_NAME}] metrics: {card.get('metrics')}")

    valuations = card.get("metric_observations", {}).get("valuations", {})
    if valuations.get("reason"):
        print(f"[{APP_NAME}] average gross exposure unavailable: {valuations['reason']}", file=sys.stderr)
    status = card.get("status")
    exit_code = 0
    if status != "completed":
        print(f"[{APP_NAME}] run {run_id} did not complete (status={status!r})", file=sys.stderr)
        exit_code = 1

    # Report trace/card inconsistencies separately from runtime failures.
    if not args.no_audit:
        try:
            from sortinostreet.evaluation.audit import verify_run
            problems = verify_run(recorder.run_dir)
            if problems:
                exit_code = 1
                print(f"[{APP_NAME}] ⚠ AUDIT FOUND {len(problems)} PROBLEM(S) — the metrics above "
                      f"are NOT self-consistent with the trace:")
                for pb in problems:
                    print(f"    - {pb}")
                print(f"[{APP_NAME}] re-check with: python -m sortinostreet.evaluation.audit {recorder.run_dir}")
            elif valuations.get("reason"):
                print(f"[{APP_NAME}] audit: available metrics agree. Gross exposure could not be verified.")
            else:
                print(f"[{APP_NAME}] audit: clean (metrics agree with saved records)")
        except Exception as e:
            # An auditor that cannot run must not silently look like an auditor that found nothing.
            exit_code = 1
            print(f"[{APP_NAME}] ⚠ audit could not run ({type(e).__name__}: {e}) — this run is "
                  f"UNVERIFIED; run `python -m sortinostreet.evaluation.audit {recorder.run_dir}` by hand")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
