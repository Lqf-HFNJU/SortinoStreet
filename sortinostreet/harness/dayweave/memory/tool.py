"""save_memory — the agent's tool for writing its layered memory.

The three layers are written at different points in the harness's 3-phase day; the lifecycle
is in harness/dayweave/memory/base.py. daily_note and global_doc take the FULL rewritten doc.

The handler enforces WHERE each layer may be written via the harness's own `agent.phase`
(the benchmark's context has no phase field), so a wrong-phase write comes back as a
corrective message rather than silently landing.
"""
from __future__ import annotations


_PHASE_LAYERS = {
    "premarket": {"daily_note"},
    "intraday": {"turn_note", "daily_note"},
    "postmarket": {"global_doc", "daily_note"},
}

# Soft character budgets for curated memory layers. Report over-budget sizes
# without truncating text; the agent owns the document content.
_SOFT_BUDGET = {"daily_chars": 4_000, "global_chars": 8_000}


def _budget_note(sizes: dict) -> dict | None:
    """The over-budget layers, with by how much — or None when everything is within budget."""
    over = {k: {"chars": sizes[k], "budget": lim, "over_by": sizes[k] - lim}
            for k, lim in _SOFT_BUDGET.items()
            if isinstance(sizes.get(k), int) and sizes[k] > lim}
    if not over:
        return None
    layer = {"daily_chars": "daily_note", "global_chars": "global_doc"}
    return {
        "over_budget": {layer[k]: v for k, v in over.items()},
        "why_it_matters": ("this doc is injected into EVERY window, so its size is spent on every "
                           "decision for the rest of the run — at a few tens of thousands of "
                           "characters it crowds out the market data you would otherwise read."),
        "what_to_do": ("next time you rewrite it, merge and compress: fold dated entries into "
                        "durable rules, drop what has stopped earning its space. Rewriting shorter "
                        "is a normal part of curating it, not a loss of memory."),
    }


def save_memory(agent, turn_note: str | None = None,
                daily_note: str | None = None, global_doc: str | None = None) -> dict:
    """HARNESS-owned: `agent` is the reference harness itself, not a BenchContext. Memory is the
    harness's private state, so it is read off the harness — the benchmark's tool context has no
    memory field."""
    memory, phase = agent.memory, agent.phase
    if memory is None:
        return {"error": "memory is disabled for this run", "reason": "memory_disabled"}
    allowed = _PHASE_LAYERS.get(phase, {"turn_note", "daily_note"})
    requested = {k for k, v in (("turn_note", turn_note), ("daily_note", daily_note),
                                ("global_doc", global_doc)) if v is not None}
    blocked = requested - allowed
    # Write each layer allowed in the current phase, even when other requested
    # layers are disallowed.
    kw = {k: v for k, v in (("turn_note", turn_note), ("daily_note", daily_note),
                            ("global_doc", global_doc)) if k in allowed and v is not None}
    if kw:
        # Pass session and window coordinates from the harness. The store's ts
        # records wall time independently.
        result = memory.save(**kw, ctx={
            "session_date": getattr(agent, "_cur_day", None),
            "turn": getattr(agent, "_turn", None),
            "phase": phase,
        })
    else:
        cur = memory.read()
        result = {"wrote": [], "sizes": {"turn_notes": len(cur["turn_notes"]),
                                         "daily_chars": len(cur["daily_note"]),
                                         "global_chars": len(cur["global_doc"])}}

    out: dict = {}
    if result["wrote"]:
        out["saved"] = result["wrote"]
        out["current_sizes"] = result["sizes"]
        budget = _budget_note(result["sizes"])
        if budget:
            out["size_warning"] = budget
    elif not blocked:
        return {"note": "nothing written (all layers empty or omitted)",
                "writable_now": sorted(allowed)}
    if blocked:
        where = {"turn_note": "intraday", "daily_note": "pre-market or intraday",
                 "global_doc": "post-market (end of day)"}
        out["not_saved"] = {layer: f"can only be written {where[layer]}"
                            for layer in sorted(blocked)}
        out["reason"] = "wrong_phase"
        out["writable_now"] = sorted(allowed)
    return out
