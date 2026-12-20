"""Inspect a saved run, comparing its recorded metrics and explaining its FIFO trades.

    python -m sortinostreet.evaluation.analyze_run RUN_ID [--results results] [--json]
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from sortinostreet.evaluation.equity import accounting_problems, metric_matches
from sortinostreet.evaluation.run_scoring import (
    annualization as _periods_per_year, is_recovery, score_run_directory,
)
from sortinostreet.evaluation.trades import match_fifo


def _recovery_analysis(ledger: list[dict], scored_ids: set[str]) -> dict:
    fills = [f for f in ledger if is_recovery(f) and f.get("side") in ("buy", "sell")]
    fills.sort(key=lambda f: (datetime.fromisoformat(f["filled_at"]), f["id"]))
    return {"n_fills": len(fills), "n_scored_fills": sum(f["id"] in scored_ids for f in fills),
            "symbols": sorted({f["symbol"] for f in fills}), "fills": fills}


def _display_trips(matches: list[dict]) -> list[dict]:
    return [{"symbol": t["symbol"], "qty": t["qty"], "entry": t["entry_price"],
             "exit": t["exit_price"], "pnl": t["pnl"]} for t in matches]


def _round_trips(fills: list[dict], *, corporate_actions=None) -> tuple[list[dict], dict]:
    matches, lots = match_fifo(fills, corporate_actions=corporate_actions)
    return _display_trips(matches), lots


def analyze(run_id: str, results_root: str = "results") -> dict:
    result = score_run_directory(Path(results_root) / run_id)
    card, trace, recomputed = result.card, result.trace, result.metrics
    stored = card.get("metrics") or {}
    checks = {}
    for key in sorted(set(stored) | set(recomputed)):
        checks[key] = {"stored": stored.get(key), "recomputed": recomputed.get(key),
                       "stored_present": key in stored, "recomputed_present": key in recomputed,
                       "match": (key in stored and key in recomputed
                                 and metric_matches(stored[key], recomputed[key], key=key))}

    fills = [f for f in result.fills if f.get("side") in ("buy", "sell")]
    scored_ids = {f["id"] for f in fills}
    trips = _display_trips(result.trips)
    by_symbol = defaultdict(lambda: {"fills": 0, "buy": 0, "sell": 0, "pnl": 0.0})
    for fill in fills:
        summary = by_symbol[fill["symbol"]]
        summary["fills"] += 1
        summary[fill["side"]] += 1
    for trade in trips:
        by_symbol[trade["symbol"]]["pnl"] += trade["pnl"]
    windows_traded = sum(any(f.get("id") in scored_ids for f in w.get("fills", []))
                         for w in trace)
    trade = {
        "n_fills": len(fills),
        "n_round_trips": len(trips),
        "symbols_traded": sorted(by_symbol),
        "per_symbol": {k: {**v, "pnl": round(v["pnl"], 2)} for k, v in
                       sorted(by_symbol.items(), key=lambda kv: -kv[1]["fills"])},
        "round_trip_gross_pnl": recomputed["realized_total"],
        "win_rate_trips": recomputed["trade_win_rate"],
        "avg_win": recomputed["avg_win"],
        "avg_loss": recomputed["avg_loss"],
        "best_trip": max(trips, key=lambda t: t["pnl"]) if trips else None,
        "worst_trip": min(trips, key=lambda t: t["pnl"]) if trips else None,
        "windows_traded": windows_traded,
        "windows_total": len(trace),
        "flat_pct": round(1 - windows_traded / len(trace), 4) if trace else 0.0,
        "total_rejects": sum(len(row.get("rejects", [])) for row in trace),
        "still_open": {s: [(round(q, 2), round(p, 2)) for q, p in lots]
                       for s, lots in result.open_lots.items() if lots},
    }
    return {"run_id": run_id, "model": card.get("llm", {}).get("model"),
            "accounting_problems": accounting_problems(card, trace),
            "recomputed_metrics": recomputed, "cross_check": checks, "trade_analysis": trade,
            "recovery_analysis": _recovery_analysis(result.ledger, scored_ids)}


def _print(rep: dict) -> None:
    print(f"\n=== run {rep['run_id']}  model={rep['model']} ===")
    for problem in rep.get("accounting_problems", []):
        print(f"[ACCOUNTING] {problem}")
    print("\n-- recomputed metrics --")
    for k, v in rep["recomputed_metrics"].items():
        print(f"  {k:24s} {v}")
    print("\n-- cross-check vs run_card --")
    for k, c in rep["cross_check"].items():
        mark = "OK" if c["match"] else "MISMATCH"
        print(f"  {k:24s} stored={c['stored']} recomputed={c['recomputed']} [{mark}]")
    t = rep["trade_analysis"]
    print("\n-- trade analysis --")
    print(f"  fills={t['n_fills']} round_trips={t['n_round_trips']} "
          f"gross_pnl={t['round_trip_gross_pnl']} trip_win_rate={t['win_rate_trips']}")
    print(f"  avg_win={t['avg_win']} avg_loss={t['avg_loss']} "
          f"flat_pct={t['flat_pct']} rejects={t['total_rejects']}")
    print(f"  symbols: {t['symbols_traded']}")
    if t["best_trip"]:
        b, w = t["best_trip"], t["worst_trip"]
        print(f"  best:  {b['symbol']} {b['qty']}@{b['entry']}->{b['exit']} = {b['pnl']:+.2f}")
        print(f"  worst: {w['symbol']} {w['qty']}@{w['entry']}->{w['exit']} = {w['pnl']:.2f}")
    print("  per-symbol:")
    for sym, s in t["per_symbol"].items():
        print(f"    {sym:6s} fills={s['fills']:3d} buy={s['buy']:3d} sell={s['sell']:3d} pnl={s['pnl']}")
    if t["still_open"]:
        print(f"  STILL OPEN at end: {t['still_open']}")
    recovered = rep.get("recovery_analysis") or {}
    if recovered.get("n_fills"):
        if recovered["n_scored_fills"]:
            print(f"\n-- recovered executions ({recovered['n_scored_fills']} included in this run) --")
        else:
            print("\n-- recovered executions (historical; excluded from this run's trade stats) --")
        print(f"  fills={recovered['n_fills']} symbols={recovered['symbols']}")


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="Offline analysis of a finished run")
    p.add_argument("run_id")
    p.add_argument("--results", default="results")
    p.add_argument("--json", action="store_true", help="dump full report as JSON")
    a = p.parse_args()
    rep = analyze(a.run_id, a.results)
    if a.json:
        print(json.dumps(rep, indent=2, default=str))
    else:
        _print(rep)
