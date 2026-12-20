"""Validate durable run records and select the committed prefix for process recovery."""
from __future__ import annotations

import copy
import json
import math
import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from sortinostreet.__about__ import APP_NAME
from sortinostreet.config.schema import TradingSessionConfig, canonical_harness_name
from sortinostreet.core.matching import validate_matching_resume
from sortinostreet.evaluation.equity import (
    accounting_problems, curve_from_records, daily_curve, session_of, uses_session_close,
    validate_initial_equity, validate_terminal, validate_terminal_checkpoint,
)
from sortinostreet.evaluation.paper_fills import parse_timestamp, read_jsonl
from sortinostreet.evaluation.trades import execution_ids, fills_from_trace
from sortinostreet.evaluation.trajectory import add_usage


def validate_cost_state(card: dict, checkpoint_state: dict, expected_cost_config=None) -> None:
    """Pure in-memory schedule/ledger validation shared by file and programmatic resumes."""
    if card.get("config", {}).get("mode") != "backtest":
        return
    import sortinostreet.markets.cost  # register the shipped fee models
    from sortinostreet.core.registry import COST_REGISTRY
    from sortinostreet.brokers.sim_costs import validate_cost_checkpoint
    cost_configs = [card.get("config", {}).get("cost")]
    if expected_cost_config is not None:
        cost_configs.append(expected_cost_config.model_dump()
                            if hasattr(expected_cost_config, "model_dump")
                            else expected_cost_config)
    for cost_config in cost_configs:
        if not isinstance(cost_config, dict) or type(cost_config.get("enabled")) is not bool:
            raise ValueError("resume requires an explicit recorded fee configuration")
        model = COST_REGISTRY.create(cost_config.get("model")) if cost_config["enabled"] else None
        validate_cost_checkpoint(checkpoint_state, model)


def validate_segment_journal(directory: Path, card: dict) -> dict:
    """Require the run card to belong to a segment in the recorded start/resume history."""
    try:
        lines = (directory / "run_segments.jsonl").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError("cannot resume without a readable run_segments.jsonl") from exc
    segment_ids = set()
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"invalid run segment journal at line {number}") from exc
        expected_event = "resume" if segment_ids else "start"
        if (not isinstance(row, dict) or row.get("event") != expected_event
                or row.get("run_id") != directory.name or row.get("history_complete") is not True
                or not isinstance(row.get("segment_id"), str) or not row["segment_id"]
                or row["segment_id"] in segment_ids):
            raise ValueError(f"invalid run segment journal at line {number}")
        segment_ids.add(row["segment_id"])
    # A crash can occur after appending a resume but before replacing the prior card.
    segment_id = card.get("segment_id")
    if not isinstance(segment_id, str) or segment_id not in segment_ids:
        raise ValueError("run card has no matching segment in run_segments.jsonl")
    return row


def checkpoint_trace(path: Path, turn: int) -> tuple[list[dict], bytes]:
    """Read the exact prefix that matches the saved simulation. Ignore only an uncommitted tail."""
    lines = path.read_bytes().splitlines(keepends=True) if path.is_file() else []
    if len(lines) < turn:
        raise ValueError("scored trace is incomplete before the resume point")
    rows = []
    for index, line in enumerate(lines[:turn]):
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise ValueError("scored trace is incomplete before the resume point") from exc
        if not isinstance(row, dict) or type(row.get("turn")) is not int or row["turn"] != index:
            raise ValueError("scored trace has missing or duplicate windows before resume")
        rows.append(row)
    for line in lines[turn:]:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or type(row.get("turn")) is not int or row["turn"] < turn:
            raise ValueError("unexpected scored row after the checkpoint prefix")
    prefix = b"".join(lines[:turn])
    return rows, prefix if not prefix or prefix.endswith(b"\n") else prefix + b"\n"


def checkpoint_ledger(path: Path, retained: list[dict]) -> bytes:
    """Verify all committed window fills before discarding newer simulation activity."""
    from sortinostreet.evaluation.run_scoring import is_recovery, validate_window_ledger

    kept, rows = [], []
    turn = len(retained)
    lines = path.read_bytes().splitlines(keepends=True) if path.exists() else []
    for number, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
        except ValueError:
            # A kill during append may leave the final, uncommitted record torn.
            if number == len(lines) and not line.endswith(b"\n"):
                break
            raise ValueError(f"invalid execution ledger row {number}") from None
        if not isinstance(row, dict):
            raise ValueError(f"invalid execution ledger row {number}")
        if not is_recovery(row):
            row_turn = row.get("turn")
            if type(row_turn) is not int or row_turn < 0:
                raise ValueError(f"invalid turn in execution ledger row {number}")
            if row_turn >= turn:
                continue
        rows.append(row)
        kept.append(line if line.endswith(b"\n") else line + b"\n")
    validate_window_ledger(retained, rows)
    return b"".join(kept)


def replace_prefix(path: Path, content: bytes) -> None:
    """A kill while trimming an uncheckpointed tail must preserve the committed prefix."""
    if path.exists() and path.read_bytes() == content:
        return
    pending = path.with_suffix(path.suffix + ".tmp")
    with pending.open("wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(pending, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _validate_backtest_schedule(recorded, config) -> None:
    """Verify the declared schedule before rebuilding the decision grid."""
    if not isinstance(recorded, dict):
        raise ValueError("backtest resume requires the original configuration")
    session = TradingSessionConfig.model_validate(recorded.get("trading_session", {}))
    if session != config.trading_session:
        raise ValueError("backtest resume trading_session differs from the original run")
    if recorded.get("ignore_market_hours", False) != config.ignore_market_hours:
        raise ValueError("backtest resume ignore_market_hours differs from the original run")
    backtest = recorded.get("backtest", {})
    if not isinstance(backtest, dict):
        raise ValueError("backtest resume requires the original backtest settings")
    if ("decision_interval_min" in backtest
            and backtest["decision_interval_min"] != config.backtest.decision_interval_min):
        raise ValueError("backtest resume decision_interval_min differs from the original run")


def validate_backtest_resume(run_dir: str | Path, *, checkpoint_state: dict | None = None,
                             up_to_turn: int | None = None, expected_mode: str | None = None,
                             expected_max_windows=..., expected_cost_config=None,
                             expected_config=None) -> dict:
    """Validate resume compatibility before changing any recorded files."""
    directory = Path(run_dir)
    if checkpoint_state is not None and not isinstance(checkpoint_state, dict):
        raise ValueError("checkpoint must be an object")
    try:
        card = json.loads((directory / "run_card.json").read_text())
    except (OSError, ValueError) as exc:
        raise ValueError("cannot resume without a readable run_card.json") from exc
    if (not isinstance(card, dict) or not isinstance(card.get("app"), dict)
            or card["app"].get("name") != APP_NAME):
        raise ValueError(f"resume requires a {APP_NAME} run card")
    validate_segment_journal(directory, card)
    if expected_config is not None:
        _validate_backtest_schedule(card.get("config"), expected_config)
        expected_mode = expected_config.mode
        expected_max_windows = expected_config.max_windows
        expected_cost_config = expected_config.cost
    validate_matching_resume(card, checkpoint_state, expected_mode=expected_mode)
    recorded_terminal = card.get("terminal")
    if recorded_terminal is not None:
        recorded_terminal = validate_terminal(recorded_terminal)
        if (recorded_terminal["reason"] == "max_windows" and expected_max_windows is not ...
                and expected_max_windows != recorded_terminal["turn"]):
            raise ValueError("a settled max_windows episode cannot be extended; start a new run")
    scoring = copy.deepcopy(card.get("scoring", {}))
    initial = validate_initial_equity(scoring.get("initial_equity"))
    scoring["initial_equity"] = initial
    terminal = None
    if checkpoint_state is not None:
        ck_turn = checkpoint_state.get("turn")
        if type(ck_turn) is not int or ck_turn < 0:
            raise ValueError("checkpoint turn must be a nonnegative integer")
        if checkpoint_state.get("run_id", directory.name) != directory.name:
            raise ValueError("checkpoint run_id does not match the run directory")
        ck_scoring = checkpoint_state.get("scoring")
        if not isinstance(ck_scoring, dict):
            raise ValueError("checkpoint lacks its scoring contract")
        validate_initial_equity(ck_scoring.get("initial_equity"))
        if ck_scoring != scoring:
            raise ValueError("checkpoint scoring state does not match the run card")
        if up_to_turn is not None and ck_turn != up_to_turn:
            raise ValueError("checkpoint turn does not match the requested resume point")
        up_to_turn = ck_turn
        validate_cost_state(card, checkpoint_state, expected_cost_config)
        terminal = checkpoint_state.get("terminal")
        if terminal is not None:
            terminal = validate_terminal_checkpoint(checkpoint_state)
            if (terminal["reason"] == "max_windows" and expected_max_windows is not ...
                    and expected_max_windows != terminal["turn"]):
                raise ValueError("a settled max_windows episode cannot be extended; start a new run")
            if recorded_terminal is not None and recorded_terminal != terminal:
                raise ValueError("checkpoint terminal accounting conflicts with the run card")
    if up_to_turn is not None:
        if type(up_to_turn) is not int or up_to_turn < 0:
            raise ValueError("resume turn must be a nonnegative integer")
        retained, _ = checkpoint_trace(directory / "trace.jsonl", up_to_turn)
        checkpoint_ledger(directory / "audit_ledger.jsonl", retained)
        execution_ids(fills_from_trace(retained))
        curve = curve_from_records(card, retained)
        # Validate the whole retained prefix before truncating any newer rows. A finite
        # intermediate zero, for example, is not a valid denominator for the next return.
        if any(point == 0 for point in curve[:-1]):
            raise ValueError("cannot continue from an intermediate zero equity")
        # A pre-terminal checkpoint may legitimately precede the card/trace tail left by a
        # crash. Validate its retained prefix, not the later final adjustment it will replay.
        accounting_card = copy.deepcopy(card)
        accounting_card["status"] = "running"
        accounting_card.pop("terminal", None)
        if terminal is not None:
            accounting_card["terminal"] = terminal
        elif recorded_terminal is not None and recorded_terminal["turn"] == up_to_turn:
            accounting_card["terminal"] = recorded_terminal
        problems = accounting_problems(accounting_card, retained)
        if problems:
            raise ValueError("invalid accounting records: " + "; ".join(problems))
        if checkpoint_state is not None and card.get("config", {}).get("mode") == "backtest":
            reference = retained[-1] if retained else initial
            checkpoint_env = checkpoint_state["env"]
            if retained and uses_session_close(card):
                cutoff = parse_timestamp(checkpoint_env["reconciled_at"], "checkpoint reconciliation")
                if cutoff != parse_timestamp(reference["valuation_at"], "last window valuation_at"):
                    raise ValueError("checkpoint reconciliation disagrees with the last scored valuation_at")
            for source, target in (("prev_equity", "net_equity"), ("cum_cost", "cum_cost")):
                if not math.isclose(checkpoint_env[source], reference[target],
                                    rel_tol=0., abs_tol=1e-6):
                    raise ValueError(f"checkpoint {source} disagrees with the retained scored curve")
    return scoring


def validate_paper_resume(run_dir: str | Path, config) -> dict:
    """Check the saved paper identity before opening accounts, logs or journals."""
    directory = Path(run_dir)
    try:
        card = json.loads((directory / "run_card.json").read_bytes())
    except FileNotFoundError:
        # The first segment commits just before the first card. Its complete
        # snapshot can recover that gap only while no run activity exists.
        segments = read_jsonl(directory / "run_segments.jsonl")
        if (not segments or segments[0].get("event") != "start"
                or any(segment.get("resume_from_turn") != 0 for segment in segments)
                or (directory / "paper_progress.json").exists()
                or any(read_jsonl(directory / name) for name in (
                    "trace.jsonl", "audit_ledger.jsonl", "recovered_fills.jsonl"))):
            raise ValueError("paper resume requires a readable run_card.json") from None
        card = segments[-1].get("run_card")
    except (OSError, ValueError) as exc:
        raise ValueError("paper resume requires a readable run_card.json") from exc
    if (not isinstance(card, dict) or card.get("run_id") != directory.name
            or not isinstance(card.get("app"), dict) or card["app"].get("name") != APP_NAME):
        raise ValueError(f"paper resume requires the original {APP_NAME} run card")
    latest = validate_segment_journal(directory, card)
    if latest["segment_id"] != card["segment_id"] and card.get("status") != "completed":
        # A previous resume published its segment, then died before replacing
        # the card. Its snapshot is the latest durable point in the chain.
        snapshot = latest.get("run_card")
        if (not isinstance(snapshot, dict) or snapshot.get("run_id") != card["run_id"]
                or snapshot.get("segment_id") != latest["segment_id"]):
            raise ValueError("invalid paper resume segment snapshot")
        card = snapshot
    validate_matching_resume(card, expected_mode="paper")
    if card.get("status") == "completed":
        raise ValueError("paper run is already completed")
    if card.get("status") not in ("running", "stopped"):
        raise ValueError("paper run must have a running or stopped status")
    original = copy.deepcopy(card.get("config"))
    if not isinstance(original, dict) or original.get("mode") != "paper":
        raise ValueError("paper resume requires the original paper configuration")
    if not card.get("execution_scope") or not card.get("execution_history_since"):
        raise ValueError("original paper account and fill history cannot be verified from this run card")
    parse_timestamp(card.get("started_at"), "paper run start")
    parse_timestamp(card["execution_history_since"], "paper execution history start")
    effective = config.model_dump(mode="json")
    # An omitted session uses the same defaults as a fresh run.
    original.setdefault("trading_session", TradingSessionConfig().model_dump(mode="json"))
    original_harness = original.get("harness")
    if not isinstance(original_harness, dict) or not isinstance(original_harness.get("name"), str):
        raise ValueError("paper resume requires the recorded harness name")
    original_harness["name"] = canonical_harness_name(original_harness["name"])
    # The historical-store settings are unused by paper. All active configuration,
    # including the trial's memory, model, schedule and limits, must still agree.
    original.pop("backtest", None)
    effective.pop("backtest", None)
    if original != effective:
        fields = sorted(key for key in original.keys() | effective.keys()
                        if original.get(key) != effective.get(key))
        raise ValueError("paper resume configuration differs from the original run: "
                         + ", ".join(fields))
    return card


def _paper_usage(card: dict, rows: list[dict]) -> dict:
    observed = copy.deepcopy(card.get("observed", {
        "tools_used": {}, "llm_calls": 0, "invocations_scored": 0, "invocations_unscored": 0}))
    if (not isinstance(observed, dict)
            or not isinstance(observed.get("tools_used"), dict)
            or any(type(n) is not int or n < 0 for n in observed["tools_used"].values())
            or any(type(observed.get(k)) is not int or observed[k] < 0
                   for k in ("llm_calls", "invocations_scored", "invocations_unscored"))
            or observed["invocations_scored"] > len(rows)):
        raise ValueError("invalid paper run usage counters")
    incomplete = card["scoring"]["initial_equity"] is not None and "observed" not in card
    # The trace is durable before its aggregate card update. Replay usage only
    # for windows that the card has yet to count.
    for row in rows[observed["invocations_scored"]:]:
        if "usage" in row:
            add_usage(observed, row["usage"])
        else:
            incomplete = True
    if incomplete:
        observed["note"] = "Tool and model usage excludes activity absent from the interrupted run card."
    observed["invocations_scored"] = len(rows)
    return observed


@dataclass
class PaperResumeRecords:
    card: dict
    rows: list[dict]
    recovered_count: int
    state: dict
    observed: dict


def paper_resume_records(directory: Path, card: dict) -> PaperResumeRecords:
    """Read committed activity and reconstruct the last known daily and terminal boundaries."""
    from sortinostreet.evaluation.run_scoring import validate_paper_terminal, validate_window_ledger

    if not all((directory / name).is_file() for name in ("trace.jsonl", "audit_ledger.jsonl")):
        raise ValueError("paper resume requires the original trace and execution ledger")
    rows = read_jsonl(directory / "trace.jsonl")
    ledger = read_jsonl(directory / "audit_ledger.jsonl")
    recovered = read_jsonl(directory / "recovered_fills.jsonl")
    execution_ids(ledger)
    validate_window_ledger(rows, ledger)
    scoring = card.get("scoring")
    if not isinstance(scoring, dict) or "initial_equity" not in scoring:
        raise ValueError("paper run lacks a recorded scoring contract")
    initial = scoring["initial_equity"]
    if initial is None:
        if rows or ledger or recovered:
            raise ValueError("original paper scoring baseline is missing for recorded activity")
    else:
        initial = validate_initial_equity(initial)
    for i, row in enumerate(rows):
        if type(row.get("turn")) is not int or row["turn"] != i:
            raise ValueError("paper trace contains a gap or a duplicate scored turn")
        parse_timestamp(row.get("as_of"), f"paper trace turn {i} as_of")
        date.fromisoformat(session_of(row, i))
    problems = accounting_problems(card, rows)
    if problems:
        raise ValueError("invalid paper accounting records: " + "; ".join(problems))
    if initial is not None and any(point == 0 for point in daily_curve(card, rows)[:-1]):
        raise ValueError("cannot continue from an intermediate zero equity")
    last = rows[-1] if rows else {}
    initial_day = initial["as_of"][:10] if initial is not None else None
    session_date = session_of(last) if rows else initial_day
    day_start = {}
    if initial is not None and session_date == initial_day:
        day_start["day_start_equity"] = initial.get("day_start_equity", initial.get("broker_equity_at_start"))
        day_start["day_start_realized"] = initial.get("day_start_realized")
    for name in ("day_start_equity", "day_start_realized"):
        value = last.get(name, day_start.get(name))
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
            raise ValueError(f"invalid paper trace {name}")
        day_start[name] = value
    terminal = card.get("terminal")
    if terminal is None and last.get("final_adjustment") is not None:
        # The terminal row was fsynced, but the process died before closing the card.
        adjustment = last["final_adjustment"]
        terminal = validate_terminal({"turn": len(rows), "reason": adjustment.get("reason"),
                                      "net_equity": last["net_equity"], "cum_cost": last["cum_cost"]})
        if "executions_through" in adjustment:
            terminal["executions_through"] = adjustment["executions_through"]
            terminal["valuation_at"] = last.get("valuation_at")
    validate_paper_terminal({**card, "terminal": terminal}, rows)
    state = {"turn": len(rows), "last_as_of": last.get("as_of"), "terminal": terminal,
             "initial_equity": initial, "started_at": card["started_at"],
             "session_date": session_date, **day_start}
    return PaperResumeRecords(card, rows, len(recovered), state, _paper_usage(card, rows))


def open_paper_order_book(directory, runtime, account_identity, *, saved=None):
    """Bind broker submissions to the run and verify the order book on resume."""
    from sortinostreet.evaluation.paper_orders import PaperOrderBook

    clock = runtime.clock
    start = min(clock.now(), clock.deadline)
    if saved is not None:
        scoring = saved.card["scoring"]
        if (scoring.get("execution_policy") != "owned_paper_orders"
                or not (directory / "paper_orders.json").is_file()):
            raise ValueError("paper resume requires the recorded order book and execution policy")
        if (account_identity != scoring.get("account_identity")
                or parse_timestamp(scoring.get("execution_deadline"), "execution deadline") != clock.deadline):
            raise ValueError("paper account or original deadline differs from the recorded run")
        start = parse_timestamp(scoring.get("execution_start"), "execution start")
    book = PaperOrderBook(directory, account_identity=account_identity, started_at=start, deadline=clock.deadline)
    if book.deadline != clock.deadline or book.start != start:
        raise ValueError("paper order book interval differs from the recorded run")
    book.bind(runtime.broker)
    return book
