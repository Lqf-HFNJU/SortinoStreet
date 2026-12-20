"""Account-state tool core — one tool, multi-`view`. Reads broker truth.

`get_account_status(view=[...])` returns one or more sections, keyed by name:
  account     -> cash / equity / buying power + positions_value / gross_exposure
  positions   -> current holdings (post-fill)
  orders      -> open/working orders (not yet filled/cancelled)
  all_orders  -> order history (incl. filled / cancelled / rejected), the `limit` most recent,
                 newest first (default 50, max 500 — Alpaca's own default and ceiling)
  fees        -> the configured fee schedule used by estimate_trade_cost.

`view` accepts a list, a comma string, or a single name.
"""
from __future__ import annotations

from sortinostreet.core.broker import exposure_block, pl_block
from sortinostreet.tools.context import BenchContext, account_to_dict, order_to_dict, position_to_dict

_DEFAULT_VIEWS = ["account", "positions", "orders"]


def _normalize(view) -> list[str]:
    """Normalize view to section names; use defaults for None or an empty selection."""
    if isinstance(view, str):
        picked = [v.strip().lower() for v in view.split(",") if v.strip()]
    elif isinstance(view, (list, tuple)):
        picked = [str(v).strip().lower() for v in view if str(v).strip()]
    else:
        picked = []
    return picked or list(_DEFAULT_VIEWS)


_VALID = {"account", "positions", "orders", "all_orders", "fees"}
_ORDERS_MAX, _ORDERS_DEFAULT = 500, 50      # mirrors the schema; Alpaca's default and ceiling


def get_account_status(ctx: BenchContext, view=None, limit: int | None = None) -> dict:
    requested = _normalize(view)
    invalid = [v for v in requested if v not in _VALID]
    if invalid:
        return {"error": f"unknown view(s): {invalid}", "reason": "invalid_view",
                "valid": sorted(_VALID), "invalid": invalid}
    # Bound order-history responses. Reject non-integer or negative limits;
    # use defaults for 0/None and report values clamped to the ceiling.
    try:
        asked = int(limit) if limit is not None else _ORDERS_DEFAULT
    except (TypeError, ValueError):
        return {"error": f"`limit` must be an integer 1-{_ORDERS_MAX}; got {limit!r}",
                "reason": "invalid_limit"}
    if asked < 0:
        return {"error": f"`limit` must be 1-{_ORDERS_MAX}; got {asked}", "reason": "invalid_limit"}
    n = max(1, min(asked or _ORDERS_DEFAULT, _ORDERS_MAX))
    out: dict = {}
    for v in requested:
        if v == "fees":
            # Expose the configured fee schedule as benchmark information.
            cm = ctx.cost_model
            if cm is None:
                out["fees"] = {"enabled": False,
                               "note": "the cost overlay is off for this run — fills are free"}
            else:
                sched = cm.fee_schedule() if hasattr(cm, "fee_schedule") else {}
                out["fees"] = {"enabled": True, "model": type(cm).__name__, **sched}
            continue
        if v == "account":
            raw = ctx.broker.get_account()      # fees are already booked into these balances
            acct = account_to_dict(raw)
            # Leverage context from the ONE definition the snapshot also uses.
            acct.update(exposure_block(ctx.broker.get_positions(), raw.equity))
            # P&L from the ONE definition (core.broker.pl_block) the snapshot also uses, so the
            # number the agent reads every window and the number this tool returns cannot drift.
            ex = ctx.execution
            acct.update(pl_block(ctx.broker, ex, raw.equity))
            if "day_pl" in acct:
                # Describe only P&L fields present in this account response.
                realized = ("realized_pl / day_realized_pl are TRADING result on closed positions, "
                            "before cost; " if "realized_pl" in acct else "")
                acct["pl_note"] = (
                    f"day_* is measured from the first window of {ex.session_date}. {realized}"
                    f"day_pl is the change in spendable equity, so it is already net of cost and "
                    f"also carries unrealized moves on open positions.")
            out["account"] = acct
        elif v == "positions":
            out["positions"] = [position_to_dict(p) for p in ctx.broker.get_positions()]
        elif v == "orders":
            out["orders"] = [order_to_dict(o) for o in ctx.broker.get_orders(open_only=True)]
        elif v == "all_orders":
            got = ctx.broker.get_orders(open_only=False, limit=n)
            out["all_orders"] = [order_to_dict(o) for o in got]
            # Use the requested history limit for both brokers and indicate a full page,
            # which may mean more orders are available.
            if len(got) >= n:
                out["all_orders_note"] = (f"showing the {n} most recent orders (newest first); older "
                                          f"ones may exist — raise `limit` (max {_ORDERS_MAX}) to see more.")
            if asked > _ORDERS_MAX:
                out["limit_note"] = f"asked for {asked}, capped at {_ORDERS_MAX}."
    return out


def get_universe(ctx: BenchContext) -> dict:
    """The tradable universe: `stocks` (name/sector + their single-stock ETFs) and
    `sector_index_etfs`. Options are not listed — see get_derivatives."""
    uni = {s.upper() for s in ctx.universe}
    stocks = []
    for sym, meta in ctx.catalog.stocks.items():
        if sym not in uni:
            continue
        etfs = [{"symbol": t, "leverage": lev, "direction": d, "name": nm}
                for (t, lev, d, nm) in meta["etfs"] if t in uni]
        stocks.append({"symbol": sym, "name": meta["name"], "sector": meta["sector"],
                       "single_stock_etfs": etfs})
    sector_etfs = [{"symbol": t, "leverage": lev, "direction": d, "tracks": tr, "name": nm}
                   for t, (lev, d, tr, nm) in ctx.catalog.sector_etfs.items() if t in uni]
    out = {"stocks": stocks, "sector_index_etfs": sector_etfs}
    # A tradable single-stock ETF can have an underlying outside the basket.
    shown = {item["symbol"] for item in stocks + sector_etfs}
    shown.update(etf["symbol"] for stock in stocks for etf in stock["single_stock_etfs"])
    other = [s for s in ctx.universe if s.upper() not in shown]
    if other:
        out["other"] = other
    return out
