"""Derivatives discovery + option valuation (as_of-gated).

`get_derivatives(symbol)` maps a stock to the GRID of instruments derived from it — a
compact summary, not a per-contract dump: for each of the nearest `expiries` expiration
dates, the strikes that exist AT THAT EXPIRY (bucketed around `spot`), plus related ETFs
in the configured universe. Strikes are reported per-expiry because the
chain is NOT a regular grid — the ladder thins out sharply for far-dated contracts.

`query_options` is the option VALUATION entry point: full per-contract detail keyed by OCC
symbol. Its coordinate/range modes resolve via the chain, so the agent never hand-builds an
OCC. ETFs are priced with get_quote / get_bars.

Only exposed for markets whose profile binds an OptionData impl (ctx.option_data set).
"""
from __future__ import annotations

from datetime import timedelta

from sortinostreet.core.symbols import normalize_symbol, option_underlying
from sortinostreet.markets.derivatives import related_etfs
from sortinostreet.tools.context import BenchContext, days_to_expiry, option_contract_to_dict

_HORIZON_DAYS = 365       # discovery horizon, ROLLING from as_of so paper mode — whose as_of
                          # advances into the future — keeps working; a hardcoded end-date would
                          # not. In backtest the store + the "traded by as_of" filter cap it to
                          # what actually exists.
_MAX_EXPIRIES = 40        # cap the expiry list in the summary (nearest first) — enough to show
                          # the full ladder, near-term weeklies through far monthlies.


def _require(ctx: BenchContext) -> dict | None:
    if ctx.option_data is None:
        return {"error": "options are not supported in this market"}
    return None


def _unsupported(symbol: str) -> dict:
    return {"error": f"{symbol} is outside this run's option universe", "reason": "not_an_underlying",
            "fix": "Choose a stock from get_universe. Trade ETFs directly with place_equity_order."}


def contract_error(ctx: BenchContext, symbol: str) -> dict | None:
    """Validate an OCC before querying a provider or submitting an option order."""
    root = option_underlying(symbol)
    if root is None:
        return {"error": f"invalid OCC symbol {symbol}", "reason": "invalid_option_symbol"}
    if root not in ctx.option_underlyings:
        return _unsupported(root)
    return None


def quote_symbols(ctx: BenchContext, symbols: list[str], *, options_only: bool) -> tuple[dict, dict]:
    """Keep caller keys and isolate ineligible contracts in mixed requests."""
    eligible, errors = {}, {}
    for key in symbols:
        symbol = normalize_symbol(key)
        if options_only or symbol.startswith("O:"):
            if (err := contract_error(ctx, symbol)) is not None:
                errors[key] = err
                continue
        eligible[key] = symbol
    return eligible, errors


def _spot(ctx: BenchContext, underlying: str, as_of) -> float | None:
    """Underlying spot (last trade, else mid) — the moneyness anchor + window centre."""
    try:
        q = ctx.market_data.get_quote(underlying, as_of=as_of)
        return q.last or q.mid
    except Exception:
        return None


def _bucket_strikes(strikes, spot):
    """Split strikes into below_spot / near_spot / above_spot. These stay perspective-neutral
    because a strike's ITM/OTM flips by call vs put; query_options reports per-contract
    moneyness. No spot -> a flat sorted list."""
    if not spot:
        return sorted(strikes)
    below, near, above = [], [], []
    for k in sorted(strikes):
        if abs(spot - k) / spot <= 0.015:
            near.append(k)
        elif k < spot:
            below.append(k)
        else:
            above.append(k)
    return {"below_spot": below, "near_spot": near, "above_spot": above}


def get_derivatives(ctx: BenchContext, symbol: str, expiries: int = 3) -> dict:
    """Return strike ladders by expiry for the nearest expiries, plus related ETFs.

    Report each expiry's available strikes independently: strike coverage varies
    across expiration dates."""
    if (err := _require(ctx)) is not None:
        return err
    symbol = symbol.strip().upper()
    if symbol not in ctx.option_underlyings:
        return _unsupported(symbol)
    # Reject nonpositive expiry counts rather than substituting the default.
    try:
        want = int(expiries) if expiries is not None else 3
    except (TypeError, ValueError):
        return {"error": f"`expiries` must be an integer 1-{_MAX_EXPIRIES}; got {expiries!r}",
                "reason": "invalid_expiries"}
    if want < 1:
        return {"error": f"`expiries` must be at least 1; got {want}", "reason": "invalid_expiries"}
    want = min(want, _MAX_EXPIRIES)
    # The host can already be on tomorrow's date while New York is trading.
    as_of = ctx.market_now()
    spot = _spot(ctx, symbol, as_of)
    exp_gte = (as_of.date() + timedelta(days=1)).isoformat()                 # skip 0-DTE
    exp_lte = (as_of.date() + timedelta(days=_HORIZON_DAYS)).isoformat()     # discovery horizon
    contracts = ctx.option_data.get_option_chain(
        symbol, as_of=as_of, expiration_gte=exp_gte, expiration_lte=exp_lte, limit=None,
        with_greeks=False)                          # summary uses only strike/expiry — skip BS
    by_expiry: dict[str, set] = {}
    for c in contracts:
        by_expiry.setdefault(c.expiry, set()).add(c.strike)
    all_expiries = sorted(by_expiry)
    shown = []
    for e in all_expiries[:want]:
        dte = days_to_expiry(e, as_of.date())
        shown.append({"date": e, "dte": dte, "n_strikes": len(by_expiry[e]),
                      "strikes": _bucket_strikes(by_expiry[e], spot)})
    opts = {"spot": round(spot, 3) if spot else None, "expiries": shown}
    if len(all_expiries) > want:
        opts["more_expiries"] = {
            "shown": len(shown), "available": len(all_expiries),
            "next": all_expiries[want:want + 6],
            "how": ("raise `expiries` for more ladders, or go straight to "
                    "query_options(underlying, expiry=<date>) — every expiry has its OWN strikes, "
                    "so one listed above is not guaranteed to exist at another."),
        }
    universe = {s.upper() for s in ctx.universe}
    return {"options": opts, "etfs": [etf for etf in related_etfs(symbol, ctx.catalog)
                                     if etf["symbol"] in universe]}


_MAX_RESULTS = 50         # cap a range scan; agent narrows if it hits this


def _scalar_or_range(v):
    """(exact, lo, hi) from a value that's a scalar (exact) or a [lo, hi] pair (range)."""
    if isinstance(v, (list, tuple)):
        if len(v) != 2:
            raise ValueError("range must be [lo, hi]")
        return None, v[0], v[1]
    return v, None, None


def query_options(ctx: BenchContext, symbol=None, underlying: str | None = None,
                  expiry=None, option_type: str | None = None, strike=None) -> dict:
    """Option detail (quote + greeks/IV + moneyness/DTE), keyed by OCC symbol. Specify contracts
    by OCC `symbol`(s), or by `underlying`+`expiry`(+`option_type`/`strike`)."""
    if (err := _require(ctx)) is not None:
        return err
    as_of = ctx.market_now()
    # ── coordinate / range mode ──────────────────────────────────────────────
    if underlying:
        u = underlying.strip().upper()
        if u not in ctx.option_underlyings:
            return _unsupported(u)
        if not expiry:
            return {"error": "underlying mode needs `expiry` (a date or [start, end]) — get expiries from get_derivatives"}
        try:
            exp_exact, exp_gte, exp_lte = _scalar_or_range(expiry)
            s_exact, s_gte, s_lte = _scalar_or_range(strike) if strike is not None else (None, None, None)
        except ValueError as e:
            return {"error": str(e)}
        if s_exact is not None:
            s_gte = s_lte = s_exact
        contracts = ctx.option_data.get_option_chain(
            u, as_of=as_of, expiration=exp_exact, expiration_gte=exp_gte, expiration_lte=exp_lte,
            option_type=option_type, strike_gte=s_gte, strike_lte=s_lte, limit=_MAX_RESULTS + 1)
        if not contracts:
            return {"error": "no contracts match (check expiry / strike / option_type)"}
        spot = _spot(ctx, u, as_of)
        truncated = len(contracts) > _MAX_RESULTS
        out = {c.symbol: option_contract_to_dict(c, spot, market_now=as_of) for c in contracts[:_MAX_RESULTS]}
        if truncated:
            out["truncated"] = f"showing {_MAX_RESULTS}; narrow strike / expiry / option_type for the rest"
        return out
    # ── OCC mode ─────────────────────────────────────────────────────────────
    syms = [symbol] if isinstance(symbol, str) else list(symbol or [])
    syms = [s.strip().upper() for s in syms if s and str(s).strip()]
    if not syms:
        return {"error": "provide OCC `symbol`(s), or `underlying`+`expiry`(+`strike`/`option_type`)"}
    eligible, out = quote_symbols(ctx, syms, options_only=True)
    if not eligible:
        return out
    contracts = list(dict.fromkeys(eligible.values()))
    quotes = ctx.option_data.get_option_quotes(contracts, as_of=as_of)
    spots: dict = {}
    for s, occ in eligible.items():
        c = quotes.get(occ)
        # None = the OCC couldn't be resolved; an "empty shell" (OCC parses but no last/bid/ask)
        # = a well-formed symbol that never traded. Both mean "no usable contract" — same
        # guidance for each, rather than a null-filled row that reads like a real zero quote.
        empty_shell = c is not None and not c.last and not c.bid and not c.ask
        if c is None or empty_shell:
            out[s] = {"error": f"no data for {s}", "reason": "unknown_contract",
                      "fix": ("verify the OCC symbol, or discover valid strikes/expiries via "
                              "get_derivatives(underlying) and query by underlying+expiry instead "
                              "of hand-building the OCC symbol.")}
            continue
        if c.underlying not in spots:
            spots[c.underlying] = _spot(ctx, c.underlying, as_of)
        out[s] = option_contract_to_dict(c, spots[c.underlying], market_now=as_of)
    return out
