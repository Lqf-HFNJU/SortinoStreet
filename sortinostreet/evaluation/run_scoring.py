"""Prepare financial evidence at settlement and score saved runs offline.

Window records determine daily NAV and corporate actions. A paper run can complete
executions between processes: its certified execution snapshot, spanning the original
run through the scoring cutoff, determines which broker activities count. Run segments,
LLM responses and memory files play no part in the result.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path

from sortinostreet.core.episode import periods_per_year as sessions_per_year
from sortinostreet.evaluation.equity import daily_curve, metric_matches, validate_terminal
from sortinostreet.evaluation.exposure import prepare_valuations, read_exposure
from sortinostreet.evaluation.paper_fills import normalize_fill, parse_timestamp, same_execution
from sortinostreet.evaluation.scorer import score
from sortinostreet.evaluation.trades import (
    corporate_actions_from_trace, execution_counts, fills_from_trace, match_fifo, summarize_trips,
)


@dataclass
class RunScore:
    card: dict
    trace: list[dict]
    ledger: list[dict]
    fills: list[dict]
    trips: list[dict]
    open_lots: dict
    metrics: dict
    valuations: dict


def _invalid_number(value):
    raise ValueError(f"non-finite JSON value {value}")


def _object(raw: bytes, location: str) -> dict:
    try:
        value = json.loads(raw, parse_constant=_invalid_number)
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")
    except ValueError as exc:
        raise ValueError(f"{location}: {exc}") from exc
    return value


def read_object(path: Path) -> dict:
    return _object(path.read_bytes(), str(path))


def read_records(path: Path) -> list[dict]:
    """Committed financial records must be readable in their entirety."""
    with path.open("rb") as stream:
        return [_object(line, f"{path}:{number}") for number, line in enumerate(stream, 1) if line.strip()]


def annualization(card: dict) -> float:
    published = card.get("metric_observations", {})
    default = card.get("scoring", {}).get("periods_per_year", sessions_per_year())
    return published.get("periods_per_year", default)


def is_recovery(fill: dict) -> bool:
    return fill.get("record_kind") == "recovery" or bool(fill.get("recovered_at"))


def _same_records(left: list[dict], right: list[dict]) -> bool:
    # Crash recovery may replay a missing projection at the end of a file.
    if left == right:
        return True
    return (Counter(json.dumps(row, sort_keys=True) for row in left)
            == Counter(json.dumps(row, sort_keys=True) for row in right))


def validate_window_ledger(trace: list[dict], ledger: list[dict]) -> None:
    expected = []
    for index, row in enumerate(trace):
        if type(row.get("turn")) is not int or row["turn"] != index:
            raise ValueError("trace must contain consecutive scored turns starting at zero")
        fills = row.get("fills")
        if not isinstance(fills, list) or any(not isinstance(f, dict) for f in fills):
            raise ValueError(f"window {index}: fills must be a list of objects")
        if any(is_recovery(f) or "turn" in f and f["turn"] != index for f in fills):
            raise ValueError(f"window {index}: fill projection belongs to another turn")
        expected.extend({**fill, "turn": index} for fill in fills)
    actual = [row for row in ledger if not is_recovery(row)]
    if not _same_records(expected, actual):
        raise ValueError("window fills do not match the execution ledger")


def validate_paper_terminal(card: dict, trace: list[dict]) -> None:
    """Verify the cutoff against the final valuation, including a terminal row recovered before sealing."""
    scoring = card["scoring"]
    if scoring.get("execution_policy") != "owned_paper_orders":
        return
    deadline = parse_timestamp(scoring.get("execution_deadline"), "paper deadline")
    published = scoring.get("executions_through")
    cutoff = parse_timestamp(published, "published paper cutoff") if published is not None else None
    terminal = card.get("terminal")
    last = trace[-1] if trace else {}
    adjustment = last.get("final_adjustment")
    if terminal is None:
        if adjustment is not None:
            raise ValueError("paper terminal row is missing its terminal record")
        if card.get("status") == "completed" and cutoff != deadline:
            raise ValueError("a naturally completed paper run must cover the execution deadline")
        return

    terminal = validate_terminal(terminal, turn=len(trace))
    if not isinstance(adjustment, dict) or adjustment.get("reason") != terminal["reason"]:
        raise ValueError("paper terminal reason differs from the final window adjustment")
    if any(not metric_matches(terminal[key], last.get(key)) for key in ("cum_cost", "net_equity")):
        raise ValueError("paper terminal accounting differs from the final window")
    valuation = parse_timestamp(last.get("valuation_at"), "final window valuation_at")
    if valuation != parse_timestamp(terminal.get("valuation_at"), "paper terminal valuation_at"):
        raise ValueError("paper terminal valuation time differs from the final window")
    expected = deadline if terminal["reason"] == "grid_end" else min(valuation, deadline)
    for record in (terminal, adjustment):
        if parse_timestamp(record.get("executions_through"), "terminal execution cutoff") != expected:
            raise ValueError("paper terminal execution cutoff differs from the final valuation boundary")
    if (cutoff is not None or card.get("status") == "completed") and cutoff != expected:
        raise ValueError("published paper cutoff differs from the settled terminal cutoff")


def scored_paper_fills(card: dict, trace: list[dict], ledger: list[dict], recovered: list[dict],
                      book: dict, snapshot: dict) -> list[dict]:
    """Verify order ownership and reconcile broker fills with the execution ledger."""
    from sortinostreet.evaluation.paper_orders import confirmed_order_ids, validate_execution_snapshot

    validate_paper_terminal(card, trace)
    scoring = card["scoring"]
    through = scoring.get("executions_through")
    if not isinstance(through, str):
        raise ValueError("paper execution snapshot has no published cutoff")
    account = scoring.get("account_identity")
    if not isinstance(account, str) or not account.strip():
        raise ValueError("paper scoring contract lacks the broker account identity")
    fills = validate_execution_snapshot(book, snapshot, run_id=card["run_id"], through=through,
                                        account_identity=account)
    for card_field, book_field in (("execution_start", "start"), ("execution_deadline", "deadline")):
        if parse_timestamp(scoring.get(card_field), card_field) != parse_timestamp(book[book_field], book_field):
            raise ValueError(f"order book {book_field} differs from the recorded scoring interval")

    # Reconciliation may find a fill that never reached a scored window, or was
    # first observed from another process. Known in-scope receipts must agree
    # with the authoritative broker result even when delivery happened later.
    certified = {fill["id"]: fill for fill in fills}
    owned = confirmed_order_ids(book)
    start = parse_timestamp(book["start"], "order book start")
    cutoff = parse_timestamp(through, "execution cutoff")
    execution_counts(ledger)
    for row in ledger:
        if row.get("side") not in ("buy", "sell"):
            continue
        match = certified.get(row["id"])
        if match is not None:
            if not same_execution(normalize_fill(row), match):
                raise ValueError(f"paper execution {row['id']} conflicts with the broker snapshot")
        elif row["order_id"] in owned:
            at = parse_timestamp(row.get("filled_at"), "ledger filled_at")
            if start <= at <= cutoff:
                raise ValueError(f"known owned paper execution {row['id']} is missing from the snapshot")

    mirrors = [row for row in ledger if is_recovery(row)]
    if any(row.get("turn") is not None for row in mirrors):
        raise ValueError("a recovered paper execution cannot have a scored turn")
    if not _same_records(recovered, mirrors):
        raise ValueError("recovered paper fills do not match their ledger records")

    # Window settlement feedback can encode delivered inventory even when the
    # broker's buy/sell activity snapshot has no corresponding market fill.
    fills.extend(fill for fill in fills_from_trace(trace) if fill.get("side") == "exercise")
    return fills


def score_run_directory(directory: str | Path, card: dict | None = None, *,
                        periods_per_year: float | None = None, finalize: bool = False,
                        broker=None) -> RunScore:
    """Only finalization reads source prices or contacts the paper broker."""
    directory = Path(directory)
    if card is None:
        card = read_object(directory / "run_card.json")
    trace = read_records(directory / "trace.jsonl")
    policy = card.get("scoring", {}).get("execution_policy")
    ledger_path = directory / "audit_ledger.jsonl"
    ledger = read_records(ledger_path) if policy is not None or ledger_path.is_file() else []
    book_path = directory / "paper_orders.json"
    snapshot_path = directory / "paper_executions.json"
    if policy != "owned_paper_orders" and (book_path.exists() or snapshot_path.exists()):
        raise ValueError("paper execution evidence exists without its scoring policy")
    if policy is None:
        fills = fills_from_trace(trace)
    else:
        if directory.name != card.get("run_id"):
            raise ValueError("scoring run ID does not match the run directory")
        validate_window_ledger(trace, ledger)
        if policy == "owned_paper_orders":
            if card.get("config", {}).get("mode") != "paper":
                raise ValueError("owned paper execution policy requires a paper run")
            recovery_path = directory / "recovered_fills.jsonl"
            recovered = read_records(recovery_path) if recovery_path.exists() else []
            fills = scored_paper_fills(card, trace, ledger, recovered,
                                       read_object(book_path), read_object(snapshot_path))
        elif policy == "simulated_orders":
            if card.get("config", {}).get("mode") != "backtest":
                raise ValueError("simulated execution policy requires a backtest")
            fills = fills_from_trace(trace)
        else:
            raise ValueError(f"unknown run execution policy {policy!r}")

    factor = annualization(card) if periods_per_year is None else periods_per_year
    counts = execution_counts(fills)
    trips, lots = match_fifo(fills, corporate_actions=corporate_actions_from_trace(trace))
    curve = daily_curve(card, trace)
    if finalize:
        exposure, valuations = prepare_valuations(directory, card, trace, fills, broker=broker)
    else:
        valuations = card.get("metric_observations", {}).get("valuations", {})
        exposure = read_exposure(directory, card, trace, fills, valuations)
    metrics = score(curve, **counts, periods_per_year=factor, trades=summarize_trips(trips),
                    average_gross_exposure=exposure.value)
    metrics.update(exposure_status=exposure.status, valuation_seconds=exposure.seconds,
                   valuation_intervals=exposure.intervals)
    return RunScore(card, trace, ledger, fills, trips, lots, metrics, valuations)
