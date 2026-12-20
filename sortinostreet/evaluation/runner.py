"""run_episode — THE decision loop. One shape, no phase vocabulary.

The framework walks the clock's decision grid and hands the harness an Observation plus the assembled
tools. Phases and memory lifecycle belong to the harness: the framework publishes session FACTS on
the Observation (mark_kind / session_date / is_first|last_decision_of_session) and the harness keeps
its own state in an opaque blob it hands us.

Two fairness rules stay framework-owned, because comparability depends on them:
  - only TRADABLE windows are scored; a closed-mark invocation is logged, never scored.
  - the decision grid — cadence and session marks — comes from the episode, never the harness. A
    harness that could shorten its own pre-open lead would see more overnight news than its rivals.
"""
from __future__ import annotations

import logging
import sys
from copy import deepcopy
from datetime import datetime

from sortinostreet.__about__ import APP_NAME
from sortinostreet.core.environment import TradingEnvironment

log = logging.getLogger(f"{APP_NAME}.runner")


def run_episode(
    harness,
    env: TradingEnvironment,
    recorder,
    *,
    session_id: str,
    tools=None,
    episode=None,          # the frozen EpisodeSpec, handed to the harness's on_episode_start hook
    obs_builder=None,
    max_windows: int | None = None,
    periods_per_year: float | None = None,
    verbose: bool = True,
    checkpoint_cb=None,
    checkpoint_every: int = 1,
    resume_state: dict | None = None,
    paper_resume: dict | None = None,
    paper_progress=None,
    paper_orders=None,
) -> dict:
    clock = env.clock
    builder = obs_builder or getattr(env, "_obs", None)
    if builder is None:
        raise ValueError("run_episode needs an obs_builder (or an env exposing one)")

    turn = 0
    terminal = None

    def finish(status: str) -> dict:
        if paper_orders is not None:
            # The cutoff of a settled window is immutable. A stopped, nonterminal
            # run publishes a snapshot through now and may extend it on resume.
            through = (datetime.fromisoformat(terminal["executions_through"]) if terminal
                       else min(clock.now(), clock.deadline))
            paper_orders.reconcile(env.broker, through=through)
            recorder.record_paper_execution_cutoff(through)
            return recorder.finalize(periods_per_year=periods_per_year, status=status, broker=env.broker)
        return recorder.finalize(periods_per_year=periods_per_year, status=status)

    if paper_resume is not None:
        turn = paper_resume["turn"]
        terminal = paper_resume["terminal"]
        obs = env.resume_paper(turn, session_date=paper_resume.get("session_date"),
                               day_start_equity=paper_resume.get("day_start_equity"),
                               day_start_realized=paper_resume.get("day_start_realized"))
        if paper_resume["initial_equity"] is None:
            recorder.record_initial_equity(obs, episode.starting_cash)
        finish_paper = terminal is not None or clock.is_done()
        # The order book independently fetches a full activity history through the
        # original cutoff. The shared account journal may extend past that time.
        env.recover_startup_fills(recorder, require_complete=finish_paper and paper_orders is None)
        if finish_paper:
            return finish("completed")
    elif resume_state is not None:
        scoring_state = getattr(recorder, "scoring_state", None)
        if callable(scoring_state) and resume_state.get("scoring") != scoring_state():
            raise ValueError("checkpoint scoring contract does not match the resumed recorder")
        matching_guard = getattr(recorder, "validate_matching_resume", None)
        if callable(matching_guard):
            matching_guard(resume_state)
        terminal = resume_state.get("terminal")
        if terminal is not None:
            from sortinostreet.evaluation.equity import validate_terminal_checkpoint
            terminal = validate_terminal_checkpoint(resume_state)
            if terminal["reason"] == "max_windows" and max_windows != terminal["turn"]:
                raise ValueError("a settled max_windows episode cannot be extended; start a new run")
        _restore_all(env, resume_state)
        turn = int(resume_state.get("turn", 0))
        if terminal is not None:
            # Its final fees and scored row are already committed. Recovering a crash during
            # shutdown must neither invoke the model nor settle the same partial day again.
            return recorder.finalize(periods_per_year=periods_per_year, status="completed")
        # A failed restore can leave memory from later windows on disk. Never invoke
        # the model until the harness and simulated account agree on the resume point.
        harness.restore(resume_state.get("harness", {}))
    else:
        initial_obs = env.reset()
        record_initial = getattr(recorder, "record_initial_equity", None)
        if callable(record_initial):
            if initial_obs is None:
                initial_obs = builder.build(turn=0, notes="")
            # The DECLARED capital is the scoring baseline, not the broker's balance right now
            # (see Recorder.record_initial_equity). The episode carries it when there is one;
            # otherwise the recorder falls back to the config it already recorded.
            record_initial(initial_obs, getattr(episode, "starting_cash", None))

    wants_closed = bool(getattr(harness, "wants_closed_windows", False))
    failed = False        # a window that dies after retries stops the run BEFORE the final pass

    def _ckpt(*, force=False):
        if checkpoint_cb is None:
            return
        if not force and checkpoint_every > 1 and turn % checkpoint_every:
            return  # avoid reading the harness's memory files on skipped windows
        state = {"turn": turn, "schema": 2}
        if force:
            state["force_checkpoint"] = True
        if terminal is not None:
            state["terminal"] = deepcopy(terminal)
        scoring_state = getattr(recorder, "scoring_state", None)
        if callable(scoring_state):
            state["scoring"] = scoring_state()
        try:
            state["harness"] = harness.state()
        except Exception as e:
            if force:
                raise
            log.warning("skipping checkpoint at turn %s, harness snapshot failed: %s", turn, e)
            return
        checkpoint_cb(state)

    # A first-window interruption also needs a complete account/clock baseline. No signal handler
    # may manufacture a checkpoint out of an arbitrary point inside an invocation or settlement.
    if resume_state is None and paper_resume is None:
        _ckpt(force=True)

    # Fires AFTER restore/baseline checkpoint and BEFORE any model invocation.
    start_hook = getattr(harness, "on_episode_start", None)
    if callable(start_hook):
        try:
            start_hook(episode, session_id)
        except Exception as e:
            log.warning("harness.on_episode_start failed: %s", e)

    while not clock.is_done():
        recover_fills = getattr(env, "recover_startup_fills", None)
        if callable(recover_fills):
            recover_fills(recorder)
        reconcile = getattr(env, "reconcile", None)
        if callable(reconcile):
            reconcile()
        obs = builder.build(turn, notes="")
        # Only the session MARKS, or a clock stepping an overnight gap fires an LLM pass per step.
        at_mark = getattr(obs, "mark_kind", "closed") in ("pre_open", "post_close")
        if paper_progress is None:
            tradable = clock.is_market_open()
        else:
            # Broker reads can span a session boundary. Reserve the slot represented
            # by this observation only if its market status and decision mark agree.
            tradable = obs.market_open and obs.mark_kind == "regular"
            at_mark = at_mark and not obs.market_open
        if tradable or (wants_closed and at_mark):
            if paper_progress is not None and not paper_progress.claim(clock, obs):
                clock.wait_next_tick()
                continue
            try:
                result = _invoke(harness, obs, session_id, tools)
            except Exception as e:
                # The harness already retried internally; a persistent failure STOPS rather than
                # limping on. Resume replays from the most recent complete checkpoint.
                log.error("window %d failed after retries — stopping; resume with --resume %s "
                          "once resolved. cause: %s", turn, session_id, e)
                if verbose:
                    print(f"[win {turn}] FAILED after retries — stopping. "
                          f"resume with: --resume {session_id}\n  cause: {e}", flush=True)
                failed = True
                break
            # Closed marks do not call env.step(). A normal model stop acknowledges delivery;
            # a capped/empty/filtered response must retain it for the next window. Executed
            # orders still proceed through step below, irrespective of completion status.
            clear_feedback = getattr(env, "clear_fill_feedback", None)
            if callable(clear_feedback) and _feedback_completed(result):
                clear_feedback()
        else:
            result = None

        if not tradable:
            # Planning and review are unscored. Reconciliation above still
            # accounts for corporate actions and any paper broker activity.
            if result is not None:
                if paper_progress is not None:
                    recorder.record_invocation(turn, result, obs, scored=False)
                    paper_progress.finished(harness)
                else:
                    _record_unscored(recorder, turn, result, obs)
            if paper_orders is not None and obs.mark_kind == "post_close":
                recorder.cache_paper_session(env.broker, obs)
            clock.wait_next_tick()
            continue

        decided = obs                       # the DECISION-time snapshot (as_of == now)
        session_index = getattr(obs, "session_index", None)
        sessions_total = getattr(obs, "sessions_total", None)
        last_regular = (getattr(getattr(env, "_broker", None), "simulated", False)
                        and bool(getattr(obs, "is_last_decision_of_session", False))
                        and type(session_index) is int and type(sessions_total) is int
                        and session_index == sessions_total)
        # env.step settles fills, accrues cost AND advances the clock — no wait_next_tick here.
        _, done, info = env.step(result.orders if result is not None else [])
        limit_reached = max_windows is not None and turn + 1 >= max_windows
        reason = ("max_windows" if limit_reached else "grid_end" if last_regular or clock.is_done()
                  else "account_depleted" if done else None)
        if reason is not None:
            finalize_window = getattr(env, "finalize_window", None)
            if callable(finalize_window):
                info = finalize_window(info, reason)
            else:
                info = {**info, "final_adjustment": {"reason": reason, "amount": 0.0}}
            terminal = {"reason": reason, "turn": turn + 1,
                        "net_equity": info["net_equity"], "cum_cost": info.get("cum_cost", 0.0)}
            if paper_orders is not None:
                valued = datetime.fromisoformat(info["valuation_at"])
                # A last broker read or observation may straddle the deadline. The
                # natural horizon always covers the full period. An early stop
                # uses the instant its actual account valuation was received.
                cutoff = clock.deadline if reason == "grid_end" else min(valued, clock.deadline)
                through = cutoff.isoformat()
                # The scored row may reach disk before the terminal card. It must
                # carry the same cutoff that recovery would read from that card.
                info["final_adjustment"]["executions_through"] = through
                terminal.update(valuation_at=info["valuation_at"], executions_through=through)
        recorder.record_window(turn, result, info, decided)
        if paper_progress is not None:
            paper_progress.finished(harness)
        if terminal is not None:
            record_terminal = getattr(recorder, "record_terminal", None)
            if callable(record_terminal):
                record_terminal(terminal)
        if verbose:
            _log_window(turn, decided, result, info)
        turn += 1
        _ckpt(force=terminal is not None)
        if done or limit_reached:
            break

    # A final pass, or a max_windows/is_done exit mid-day silently skips the harness's end-of-day
    # reflection. Not on a FAILED run: it would fail too, or write a spurious end-of-day memory
    # onto a run that will --resume.
    end_hook = getattr(harness, "on_episode_end", None)
    if callable(end_hook) and not failed:
        recover_fills = getattr(env, "recover_startup_fills", None)
        if callable(recover_fills):
            recover_fills(recorder)
        reconcile = getattr(env, "reconcile", None)
        if callable(reconcile):
            reconcile()
        try:
            # The same tool surface invoke() gets — a final pass must not assemble its own.
            end_hook(builder.build(turn, notes=""), tools=tools)
        except Exception as e:
            log.warning("harness.on_episode_end failed: %s", e)
    # Failed windows stop the run; finalize retains metrics for completed windows.
    return finish("stopped" if failed else "completed")


def _invoke(harness, obs, session_id, tools):
    """ONE signature, declared by the ABC: invoke(observation, tools, session_id=...). Never sniff
    parameter names to pick a calling convention — it fails far from the cause."""
    return harness.invoke(obs, tools, session_id=session_id)


def _feedback_completed(result) -> bool:
    """Consume feedback on normal stop; default to consumption when no status is supplied."""
    raw = getattr(result, "raw", None)
    if not isinstance(raw, dict) or "completion_reason" not in raw:
        return True
    return (raw["completion_reason"] == "stop" and not raw.get("iteration_exhausted")
            and not raw.get("reflection_pending"))


def _record_unscored(recorder, turn: int, result, obs) -> None:
    """Report a closed-mark invocation without scoring it. Optional on the recorder."""
    fn = getattr(recorder, "record_invocation", None)
    if callable(fn):
        try:
            fn(turn, result, obs, scored=False)
        except Exception:
            pass


def _restore_all(env, resume_state: dict) -> None:
    """Rebuild env + broker + clock from a checkpoint. Each component owns a disjoint slice."""
    broker = getattr(env, "_broker", None)
    if getattr(broker, "simulated", False) and resume_state:
        from sortinostreet.core.matching import validate_sim_checkpoint
        validate_sim_checkpoint(resume_state)
        cost_guard = getattr(broker, "validate_checkpoint", None)
        if callable(cost_guard):
            cost_guard(resume_state)
        clock_guard = getattr(env.clock, "validate_checkpoint", None)
        if callable(clock_guard):
            clock_guard(resume_state.get("clock"),
                        expected_time=resume_state.get("env", {}).get("reconciled_at"))
    if "clock" in resume_state and hasattr(env.clock, "restore"):
        env.clock.restore(resume_state["clock"])
    if broker is not None and "broker" in resume_state and hasattr(broker, "restore"):
        broker.restore(resume_state["broker"])
        if hasattr(broker, "bind_clock"):
            broker._clock = env.clock          # rebind live clock (last_ts already restored)
    if "env" in resume_state and hasattr(env, "restore"):
        env.restore(resume_state["env"])


def _log_window(turn, obs, result, info) -> None:
    from zoneinfo import ZoneInfo
    rejects = info.get("rejects", [])
    try:
        as_of_str = obs.as_of.astimezone(ZoneInfo(obs.market_tz)).isoformat()
    except Exception:
        as_of_str = obs.as_of.isoformat()
    n_orders = len(result.orders) if result is not None else 0
    n_tools = len(result.tool_calls) if result is not None else 0
    line = (f"[win {turn:>3}] {as_of_str} open={obs.market_open} mark={obs.mark_kind} "
            f"orders={n_orders} fills={len(info.get('fills', []))} "
            f"rejects={len(rejects)} cost={info.get('window_cost', 0.0):.2f} "
            f"gross={info.get('gross_equity'):.2f} net={info.get('net_equity'):.2f} "
            f"tools={n_tools}")
    if rejects:
        line += " | reject_reasons=" + "; ".join(
            f"{r.get('symbol','?')}:{r.get('reason','')}" for r in rejects[:5])
    print(line, flush=True)
    sys.stdout.flush()
    log.info("window %d outcome │ orders=%d fills=%d rejects=%d cost=%.2f gross=%.2f net=%.2f%s",
             turn, n_orders, len(info.get("fills", [])), len(rejects),
             info.get("window_cost", 0.0),
             info.get("gross_equity", 0.0), info.get("net_equity", 0.0),
             ("" if not rejects else " │ rejects=" + str(rejects)))
