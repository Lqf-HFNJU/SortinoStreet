"""Check a finished run against its recorded scoring contract, using only local evidence.

    python -m sortinostreet.evaluation.audit results/RUN_ID
"""
from __future__ import annotations

import sys
from pathlib import Path

from sortinostreet.evaluation.equity import accounting_problems, metric_matches, session_of
from sortinostreet.evaluation.paper_fills import parse_timestamp
from sortinostreet.evaluation.run_scoring import read_object, score_run_directory


def _window_problems(card: dict, trace: list[dict], metrics: dict) -> list[str]:
    problems = []
    if any(type(row.get("turn")) is not int or row["turn"] != index
           for index, row in enumerate(trace)):
        problems.append("trace must contain consecutive scored turns starting at zero")
    closed = [row.get("as_of") for row in trace if row.get("market_open") is False]
    if closed:
        problems.append(f"{len(closed)} scored window(s) were not tradable (first {closed[0]}) "
                        "— equity must be sampled at decision points")

    days = len({session_of(row, i) for i, row in enumerate(trace)
                if row.get("market_open") is not False})
    initial = card.get("scoring", {}).get("initial_equity")
    points = days + 1 if initial is not None else 0
    for key, expected in (("trading_days", days), ("equity_points", points),
                          ("daily_return_samples", days)):
        if type(metrics.get(key)) is not int or metrics[key] != expected:
            problems.append(f"{key} must equal {expected} for {days} scored trading day(s)")
    count = (card.get("observed") or {}).get("invocations_scored")
    if type(count) is not int or count != len(trace):
        problems.append(f"observed.invocations_scored ({count!r}) != scored windows ({len(trace)})")

    previous = None
    for index, row in enumerate(trace):
        at = parse_timestamp(row.get("as_of"), f"window {index}.as_of")
        if index == 0 and initial and parse_timestamp(initial["as_of"], "initial_equity.as_of") > at:
            problems.append("initial_equity.as_of is after the first scored decision")
        if previous is not None and at < previous:
            problems.append(f"decision time moves backwards at window {index}")
        previous = at
    return problems


def _provenance_problems(card: dict) -> list[str]:
    problems = []
    # A rejected request for an unknown tool does not establish harness capability.
    observed = card.get("observed") or {}
    undeclared = observed.get("undeclared_features") or []
    catalog = card.get("tool_catalog")
    if isinstance(catalog, dict):
        declared = set(catalog.get("core") or []) | set(catalog.get("harness") or [])
        feature_tools = {"memory": "save_memory", "skills": "load_skill", "sandbox": "run_bash"}
        undeclared = [feature for feature in undeclared
                      if feature not in feature_tools or feature_tools[feature] in declared]
    if undeclared:
        problems.append(f"harness used {undeclared} but did not declare them in its manifest features")
    if not card.get("episode"):
        problems.append("no episode spec: this run cannot be joined to another on the same world")
    if not card.get("harness_manifest"):
        problems.append("no harness_manifest: the harness axis is unattributable")
    return problems


def verify_run(run_dir: str | Path) -> list[str]:
    """Return evidence, accounting, provenance and published-metric discrepancies."""
    directory = Path(run_dir)
    card_path = directory / "run_card.json"
    if not card_path.is_file():
        return [f"no run_card.json in {directory}"]
    problems = []
    try:
        card = read_object(card_path)
        status = card.get("status")
        if status != "completed":
            problems.append(f"run is not completed (status={status!r}); "
                            "verification is only meaningful on a finished run")
        result = score_run_directory(directory, card)
        metrics = card.get("metrics") or {}
        if "metric_observations" not in card and card.get("app", {}).get("version"):
            problems.append("missing metric observations")
        if not isinstance(metrics, dict):
            raise ValueError("run_card.metrics must be an object")
        for key in sorted(set(metrics) | set(result.metrics)):
            if key not in metrics:
                problems.append(f"metric {key} is missing from the card")
            elif key not in result.metrics:
                problems.append(f"metric {key} is not produced by the scorer")
            elif not metric_matches(metrics[key], result.metrics[key], key=key):
                problems.append(f"metric {key} in the card ({metrics[key]!r}) != "
                                f"recomputed from records ({result.metrics[key]!r})")
        problems.extend(accounting_problems(card, result.trace))
        problems.extend(_window_problems(card, result.trace, metrics))
        problems.extend(_provenance_problems(card))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        problems.append(f"invalid scoring records: {exc}")
    return problems


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print("python -m sortinostreet.evaluation.audit results/<run_id>")   # the Usage line of the docstring above
        return 2
    bad = 0
    for path in args:
        problems = verify_run(path)
        if problems:
            bad += 1
            print(f"[FAIL] {path}")
            for p in problems:
                print(f"   - {p}")
        else:
            print(f"[OK]   {path}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
