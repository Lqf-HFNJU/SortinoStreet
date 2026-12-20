"""Market-data tool cores — read-only research primitives, all as_of-gated.

Each reads `ctx.clock.now()` as the as_of (the caller cannot pass time in), then
delegates to the routed MarketData. Returns model-facing dicts.
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sortinostreet.core.symbols import normalize_symbol
from sortinostreet.tools.context import (
    BenchContext, bars_to_dict, news_to_dict, quote_to_dict,
)
from sortinostreet.tools.options import contract_error, quote_symbols


def get_bars(ctx: BenchContext, symbol: str, timeframe: str = "5min", lookback: int = 60) -> dict:
    """Compact OHLCV view (summary + cap_rows envelope, market-local timestamps)."""
    if type(lookback) is not int or not 1 <= lookback <= 500:
        return {"error": "lookback must be an integer between 1 and 500", "reason": "bad_lookback"}
    symbol = normalize_symbol(symbol)
    if symbol.startswith("O:") and (err := contract_error(ctx, symbol)) is not None:
        return err
    tz = getattr(ctx, "market_tz", "UTC")
    try:
        bars = ctx.market_data.get_bars(symbol, timeframe, lookback, as_of=ctx.clock.now())
    except ValueError as e:
        # Reject unsupported timeframes so the requested bar duration is explicit.
        return {"error": str(e), "reason": "bad_timeframe",
                "fix": "use an enum value spelled in full, e.g. '15min' not '15m'."}
    out = _humanize(bars_to_dict(bars, tz=tz))
    if bars.current_minute == "unavailable":
        # A quote can still be available before the first eligible print.
        # Keep it separate from OHLCV and never invent a zero-volume candle.
        try:
            quote = ctx.market_data.get_quote(symbol, as_of=bars.as_of)
            if quote.quote_ts is None or quote.quote_ts <= bars.as_of:
                snapshot = quote_to_dict(quote, market_open=True, tz=tz)
                out["latest_quote"] = _humanize({k: snapshot[k] for k in (
                    "last", "bid", "ask", "last_trade_time", "freshness")})
        except Exception:
            out["latest_quote"] = None
    n = len(bars.bars)
    if 0 < n < lookback:        # source had fewer bars than asked
        out["availability"] = f"requested {lookback}, only {n} bars available for this timeframe/session"
    return out


def get_quote(ctx: BenchContext, symbol) -> dict:
    """Rich price snapshot keyed by symbol. `symbol` is a ticker or a list of tickers."""
    syms = [symbol] if isinstance(symbol, str) else list(symbol or [])
    syms = [s.strip().upper() for s in syms if s and str(s).strip()]
    if not syms:
        return {"error": "provide one or more symbols"}
    eligible, out = quote_symbols(ctx, syms, options_only=False)
    if not eligible:
        return out
    as_of = ctx.clock.now()
    open_ = ctx.clock.is_market_open()
    tz = getattr(ctx, "market_tz", "UTC")
    schedule = getattr(ctx.market_data, "schedule", None) if ctx.mode == "backtest" else None
    quotes = ctx.market_data.get_quotes(list(dict.fromkeys(eligible.values())), as_of=as_of)
    for s, ticker in eligible.items():
        q = quotes.get(ticker)
        if q is None:
            out[s] = {"error": f"no quote data for {s}", "reason": "no_data",
                      "fix": ("no price available for this symbol right now. If it's a valid covered "
                              "symbol, retry; if unsure it's covered, check get_universe for the "
                              "tradable set.")}
            continue
        d = _humanize(quote_to_dict(q, market_open=open_, tz=tz, schedule=schedule))
        # a valid ticker always has a positive last price (even closed); a fully-empty quote
        # means the symbol is unknown/invalid — don't pass off last=0 as a real price.
        day = d.get("day") or {}
        if not d.get("last") and not day.get("prev_close") and not d.get("volume"):
            out[s] = {"error": f"no quote data for {s}",
                      "reason": "unknown_symbol",
                      "fix": ("this symbol has no price data. To find what you CAN query/trade: call "
                              "get_universe (it lists every tradable stock + ETF). For options on a "
                              "stock use get_derivatives / query_options. For macro & cross-asset "
                              "signals (VIX, oil, dollar, gold, indices) use get_macro.")}
        else:
            # Include scheduled upcoming dividends with the quote. Long holders receive
            # and short holders owe the cash adjustment; ETF calendars are available here
            # even when company fundamentals are not.
            ca = None if ticker.startswith("O:") else _upcoming_ex(ctx, ticker)
            if ca:
                d["upcoming_ex_dividend"] = ca
            out[s] = d
    return out


def _upcoming_ex(ctx: BenchContext, symbol: str) -> dict | None:
    """Next published ex-dividend schedule; its amount can still be unavailable."""
    fn = getattr(ctx.market_data, "corporate_actions", None)
    if not callable(fn):
        return None
    try:
        ca = fn(symbol, as_of=ctx.clock.now()) or {}
    except Exception:
        return None
    nxt = (ca.get("upcoming_dividends") or [None])[0]
    return nxt or None


def _norm_view(view):
    """Normalize a list or comma-separated view string to section names, or None."""
    if view is None:
        return None
    if isinstance(view, str):
        parts = [v.strip() for v in view.split(",") if v.strip()]
        return parts or None
    if isinstance(view, (list, tuple)):
        return [str(v).strip() for v in view if str(v).strip()] or None
    return view


def _parse_since(since, market_tz: str = "UTC") -> datetime | None:
    """Parse since as a timezone-aware datetime.

    Naive values use the market timezone. Preserve an explicit offset supplied
    in the input; fall back to UTC if the market timezone cannot be resolved."""
    if not since:
        return None
    try:
        dt = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo:
        return dt
    try:
        return dt.replace(tzinfo=ZoneInfo(market_tz))
    except Exception:
        return dt.replace(tzinfo=timezone.utc)      # Fall back to UTC when the market timezone cannot be resolved.


def _humanize_num(v):
    """Big magnitudes -> compact M/B/T strings (market cap, revenue, shares, …). Smaller
    floats are rounded to 3 decimals; ints (years/counts/shares) stay exact."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return v
    a = abs(v)
    if a >= 1e12:
        return f"{v / 1e12:.2f}T"
    if a >= 1e9:
        return f"{v / 1e9:.2f}B"
    if a >= 1e6:
        return f"{v / 1e6:.2f}M"
    return round(v, 3) if isinstance(v, float) else v


# Keep fields used in arithmetic numeric. Format prose-facing magnitudes such
# as market cap, revenue, and shares compactly.
_NUMERIC_KEYS = frozenset({
    "volume", "v", "turnover", "turnover_rate_pct", "avg_volume", "shares_outstanding",
    "open", "high", "low", "close", "o", "h", "l", "c", "last", "vwap",
    "bid", "ask", "mid", "prev_close", "day_open", "day_high", "day_low",
})
# Display share and contract counts as whole numbers, including resampled volumes.
_WHOLE_KEYS = frozenset({"volume", "v", "avg_volume", "shares_outstanding", "turnover"})


def _humanize(obj, key=None):
    if isinstance(obj, dict):
        return {k: _humanize(x, k) for k, x in obj.items()}
    if isinstance(obj, list):
        return [_humanize(x, key) for x in obj]
    # numpy scalars come straight off the parquet frames. They survive json.dumps only via
    # `default=str`, which would turn a number into a quoted string — the very type drift this
    # function is meant to prevent. Convert to plain Python first.
    if hasattr(obj, "item") and not isinstance(obj, (str, bytes)):
        try:
            obj = obj.item()
        except (AttributeError, ValueError):
            pass
    if key in _NUMERIC_KEYS:
        if isinstance(obj, float):
            return round(obj) if key in _WHOLE_KEYS else round(obj, 4)
        return obj
    return _humanize_num(obj)


_FUNDAMENTAL_VIEWS = frozenset({
    "profile", "valuation", "financials", "analyst", "ownership", "insider", "estimates",
    "calendar", "research", "alt_data", "earnings_history", "institutional_holders",
    "analyst_changes",
})   # Keep these names aligned with the schema enum in tools/__init__.py.


def get_fundamentals(ctx: BenchContext, symbol: str, view=None) -> dict:
    """Fundamentals keyed by section. `view` (list/comma-string) selects sections; omit for the
    LEAN default (profile/valuation/financials/analyst/ownership/calendar). The DEEP views come
    back ONLY when named, so a missing section may just be one nobody asked for."""
    # ETFs have no company fundamentals — the store returns a half-empty profile (name only)
    # that reads like a broken result, so short-circuit with a clear message instead.
    sym = (symbol or "").strip().upper()
    if sym and sym not in ctx.catalog.stocks and sym in ctx.catalog.symbols():
        etf_hint = ("ETFs have no company fundamentals (no earnings/valuation/ownership) — "
                    "use get_quote/get_bars for their price. Fundamentals exist only for the "
                    "underlying STOCKS (get_universe → `stocks`).")
        return {"error": f"{sym} is an ETF — no fundamentals", "reason": "not_a_stock", "fix": etf_hint}
    # Validate view names at the tool boundary so an unknown name is distinct
    # from a valid section without point-in-time data.
    views = _norm_view(view)
    if views:
        unknown = [v for v in views if v.lower() not in _FUNDAMENTAL_VIEWS]
        if unknown:
            return {"error": f"unknown view(s): {unknown}", "reason": "invalid_view",
                    "valid": sorted(_FUNDAMENTAL_VIEWS)}
    # Reject symbols outside the configured universe before requesting a section;
    # an empty section is reserved for a covered symbol without that data.
    if sym and sym not in ctx.catalog.stocks:
        return {"error": f"{sym} is not in this world's tradable universe", "reason": "unknown_symbol",
                "fix": ("call get_universe for the symbols that exist here. An empty section for a "
                        "COVERED symbol means that section has no data; this symbol has none of any "
                        "kind.")}
    data = ctx.market_data.get_fundamentals(sym, as_of=ctx.clock.now(), view=views)
    # Unknown-symbol detection: ONLY when the agent asked for the default lean snapshot
    # (view=None) and EVERY one of those sections is empty. A targeted single-view request that
    # comes back empty means "this section isn't available for this symbol" (the documented
    # contract), not "symbol is bad".
    def _empty(v):
        if not isinstance(v, dict):
            return False
        if v.get("note") == "unavailable":
            return True
        return all(x is None or (isinstance(x, list) and not x)
                   or (isinstance(x, dict) and _empty(x))
                   for x in v.values())
    if view is None and data and all(_empty(v) for v in data.values()):
        return {"error": f"no fundamentals data for {symbol!r}",
                "reason": "unknown_symbol",
                "fix": ("fundamentals exist only for the underlying STOCKS (get_universe → `stocks`), "
                        "not ETFs and not names outside the universe. ETFs have prices (get_quote/"
                        "get_bars) but no company fundamentals.")}
    return _humanize(data)


_NEWS_MAX, _NEWS_DEFAULT = 20, 5      # mirrors the schema's maximum / default


def get_news(ctx: BenchContext, scope: str = "stock", symbol: str | None = None,
             since: str | None = None, limit: int = 5) -> dict:
    """News for scope='stock' (per-symbol) or 'macro' (market-wide). `since` (ISO) sets the
    lower time bound; as_of is always the upper bound (no future news)."""
    as_of = ctx.clock.now()
    s = _parse_since(since, getattr(ctx, "market_tz", "UTC"))
    # Enforce the schema limit and report clamping. Reject nonpositive limits.
    try:
        asked = int(limit) if limit is not None else _NEWS_DEFAULT
    except (TypeError, ValueError):
        return {"error": f"`limit` must be an integer 1-{_NEWS_MAX}; got {limit!r}",
                "reason": "invalid_limit"}
    if asked < 0:
        return {"error": f"`limit` must be 1-{_NEWS_MAX}; got {asked}", "reason": "invalid_limit"}
    limit = max(1, min(asked or _NEWS_DEFAULT, _NEWS_MAX))
    if scope == "macro":
        items = ctx.market_data.get_macro_news(as_of=as_of, since=s, limit=limit)
    elif scope == "stock":
        if not symbol:
            return {"error": "scope='stock' requires `symbol`"}
        items = ctx.market_data.get_news(symbol, as_of=as_of, since=s, limit=limit)
    else:
        return {"error": f"unknown scope {scope!r}; use 'stock' or 'macro'"}
    # backtest drops the url: no network there, and fetching a live page would leak edits made
    # after publication.
    out = news_to_dict(items, tz=getattr(ctx, "market_tz", "UTC"),
                       include_url=(ctx.mode != "backtest"))
    if asked and asked > _NEWS_MAX:
        out["limit_note"] = (f"asked for {asked}, capped at {_NEWS_MAX} — narrow the window with "
                             f"`since` instead of widening `limit`.")
    # an empty per-stock result is ambiguous: typo'd ticker, or genuinely quiet news week.
    # Flag the ambiguity so the agent verifies the symbol rather than assuming "no news".
    if scope == "stock" and not out.get("items"):
        out["reason"] = "no_news"
        out["note"] = (f"no news for {symbol} in this window. Covered symbols are the stocks in "
                       "get_universe — if it isn't one, there's no coverage; otherwise it may just "
                       "be a quiet period, so widen `since` to look further back.")
    return out


def _localize_as_of(obj, tz: str):
    """Convert as_of strings in a macro result tree to market-local time in place.

    Providers retain source timestamps; the tool layer owns presentation timezone."""
    from zoneinfo import ZoneInfo
    try:
        zone = ZoneInfo(tz)
    except Exception:
        return obj
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "as_of" and isinstance(v, str):
                try:
                    obj[k] = datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(zone).isoformat()
                except ValueError:
                    pass
            else:
                _localize_as_of(v, tz)
    elif isinstance(obj, list):
        for x in obj:
            _localize_as_of(x, tz)
    return obj


def get_macro(ctx: BenchContext, view=None) -> dict:
    """Macroeconomic snapshot. `view` (list/comma-string) selects sections; omit for the lean
    default (market_proxies + equity_indices + yield_curve)."""
    data = ctx.market_data.get_macro(as_of=ctx.clock.now(), view=_norm_view(view))
    return _localize_as_of(_humanize(data), getattr(ctx, "market_tz", "UTC"))
