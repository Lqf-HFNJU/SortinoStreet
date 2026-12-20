"""Context and JSON serializers shared by benchmark tools.

Tool functions take fn(ctx, **args) and read as_of from ctx.clock.now(). Callers
cannot supply an observation time. In-process and MCP bindings use the same
functions and JSON-serializable results."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sortinostreet.core.broker import Broker
from sortinostreet.core.clock import Clock
from sortinostreet.core.cost import CostModel
from sortinostreet.core.market_data import MarketData
from sortinostreet.core.models import (
    Account, Bar, Bars, NewsItem, OptionContract, Order, OrderStatus, Position, Quote,
    WindowExecution, order_size_fields,
)
from sortinostreet.core.option_data import OptionData
from sortinostreet.core.rules import MarketRules
from sortinostreet.core.session import RTH_CLOSE_MIN, RTH_OPEN_MIN
from sortinostreet.markets.us_equity_hours import RegularSchedule, is_overnight
from sortinostreet.markets.universe import DEFAULT_CATALOG, InstrumentCatalog


@dataclass
class BenchContext:
    """Benchmark state and services available to core tool functions.

    Includes data, broker, clock, market rules, tradable universe, costs, the current
    execution ledger, mode, and presentation timezone. Harness-owned memory, skills,
    sandbox, and phase are excluded. Mode identifies the broker/data/clock setup
    and participates in network-policy enforcement."""
    market_data: MarketData
    broker: Broker
    clock: Clock
    rules: MarketRules
    universe: list[str]
    mode: str = "paper"
    option_data: OptionData | None = None
    search_provider: object | None = None        # tools.search.SearchProvider for web_search
    cost_model: CostModel | None = None          # cost model for fee disclosures and estimates (None => off)
    execution: WindowExecution | None = None      # per-window execution ledger (tools write, env reads/resets)
    market_tz: str = "UTC"
    catalog: InstrumentCatalog = DEFAULT_CATALOG

    @property
    def option_underlyings(self) -> set[str]:
        return self.catalog.option_underlyings(self.universe)

    def market_now(self) -> datetime:
        """The current instant in exchange time, including local calendar date."""
        now = self.clock.now()
        zone = ZoneInfo(self.market_tz)
        return now.astimezone(zone) if now.tzinfo is not None else now.replace(tzinfo=zone)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


# ── serializers (model-facing JSON) ──────────────────────────────────────────
def _bar_tz(dt: datetime | None, zone) -> str | None:
    """ISO timestamp presented in the market's local clock (consistent with quote/news)."""
    if dt is None:
        return None
    if zone is not None:
        dt = dt.astimezone(zone)          # zone is already a resolved ZoneInfo; cannot raise here
    return dt.isoformat(timespec="minutes")


def _downsample(raw: list, cap: int) -> tuple[list, dict | None]:
    """Bound the row count to `cap`: aggregate the OLDER bars into coarser buckets while
    keeping the most recent bar EXACT (pinned), so the latest price never blurs. OHLCV
    aggregation matches the quote convention (o=first, h=max, l=min, c=last, v=sum)."""
    n = len(raw)
    if n <= cap:
        return raw, None
    k = -(-(n - 1) // (cap - 1))            # ceil((n-1)/(cap-1)); reserve 1 slot for the pinned last bar
    older = raw[:-1]
    buckets = [older[i:i + k] for i in range(0, len(older), k)]
    agg = [
        Bar(timestamp=c[0].timestamp, open=c[0].open, high=max(x.high for x in c),
            low=min(x.low for x in c), close=c[-1].close, volume=sum(x.volume for x in c))
        for c in buckets
    ]
    display = agg + [raw[-1]]
    note = {"raw_bars": n, "returned_bars": len(display), "factor": k,
            "note": f"older bars aggregated every {k}x; latest bar exact"}
    return display, note


def bars_to_dict(b: Bars, *, tz: str = "UTC", cap_rows: int = 120) -> dict:
    """Compact price-action view. `summary` is computed over the FULL raw series, not over the
    `cap_rows`-downsampled `bars`. Timestamps are market-local."""
    try:
        zone = ZoneInfo(tz)
    except Exception:
        zone = None
    raw = b.bars
    summary = None
    if raw:
        first, last = raw[0], raw[-1]
        change = last.close - first.open
        summary = {
            "open": first.open, "close": last.close,
            "high": max(x.high for x in raw), "low": min(x.low for x in raw),
            "change": round(change, 4),
            "window_change_pct": round(change / first.open * 100, 3) if first.open else None,
            "volume": sum(x.volume for x in raw), "n_bars": len(raw),
            "start": _bar_tz(first.timestamp, zone), "end": _bar_tz(last.timestamp, zone),
        }
    display, sampling = _downsample(raw, cap_rows)
    out = {
        "symbol": b.symbol, "timeframe": b.timeframe, "as_of": _iso(b.as_of),
        "summary": summary,
        "bars": [
            {"t": _bar_tz(x.timestamp, zone), "o": x.open, "h": x.high, "l": x.low,
             "c": x.close, "v": x.volume}
            for x in display
        ],
    }
    if sampling is not None:
        out["sampling"] = sampling
    if b.current_minute:
        out["current_minute"] = b.current_minute
    if raw and b.last_bar_complete is False:
        out["last_bar"] = {
            "complete": False, "covers_min": b.bar_minutes,
            "note": "This bar is forming. Its close is provisional and its range and volume can change.",
        }
    if not raw:
        out["reason"] = "no_data"
        out["fix"] = ("no bars for this symbol. If it's a valid covered symbol, the window may be "
                      "empty (market closed / thin session) — widen the lookback or use a larger "
                      "timeframe. If unsure it's covered, check get_universe for the tradable set.")
    return out


def quote_to_dict(q: Quote, market_open: bool = True, tz: str = "UTC", *,
                  schedule: RegularSchedule | None = None) -> dict:
    """Rich snapshot. `last` (last trade) is the headline price; bid/ask can be stale/zero
    off-hours, so `mid`/`spread_bps` are only computed when both are valid. `last_trade_time`
    is when that trade actually printed (market-local); `freshness` grades how trustworthy the
    price is given its age (the free IEX feed can lag)."""
    bid, ask, last = q.bid, q.ask, q.last
    valid_ba = bool(bid and ask and bid > 0 and ask > 0)
    mid = (bid + ask) / 2 if valid_ba else None
    spread_bps = round((ask - bid) / mid * 10000, 1) if (valid_ba and mid) else None
    if spread_bps is not None and spread_bps > 500:
        mid = None      # >5% spread = stale/garbage bid-or-ask; a confidently-wrong mid is worse
                        # than null. spread_bps stays, as the warning signal.
    change = change_pct = None
    if q.prev_close and last:
        change = round(last - q.prev_close, 4)
        change_pct = round((last / q.prev_close - 1) * 100, 3)
    # turnover_rate = today's volume as a fraction of shares outstanding (换手率, a liquidity gauge)
    turnover_rate_pct = None
    if q.volume and q.shares_outstanding:
        turnover_rate_pct = round(q.volume / q.shares_outstanding * 100, 3)
    # Option dollar turnover uses volume × per-share premium × 100.
    mult = 100 if (q.symbol or "").startswith("O:") else 1
    typ = (q.day_high + q.day_low + last) / 3 if (q.day_high and q.day_low and last) else last
    turnover = round(q.volume * typ * mult) if (q.volume and typ) else None
    amplitude_pct = None
    if q.day_high and q.day_low and q.prev_close:
        amplitude_pct = round((q.day_high - q.day_low) / q.prev_close * 100, 3)
    age = None
    if q.quote_ts is not None:
        # Clamp age to zero: replay quotes use the final second of the bar, while
        # as_of can be that same bar's start label.
        age = max(0, int((q.as_of - q.quote_ts).total_seconds()))
    if not market_open:
        status = "closed"
    elif age is None:
        status = "delayed"                       # no tick ts (e.g. yfinance ~15-min delayed)
    elif age <= 30:
        status = "realtime"
    elif age <= 300:
        status = "delayed"
    else:
        status = "stale"
    t = q.quote_ts
    try:
        if t is not None:
            t = t.astimezone(ZoneInfo(tz))
    except Exception:
        pass
    # Classify the last trade on its own date, even when the quote is stale.
    session = None
    if t is not None:
        mins = t.hour * 60 + t.minute
        if tz == "America/New_York" and not q.symbol.startswith("O:") and is_overnight(t):
            session = "overnight"
        elif mins < RTH_OPEN_MIN:
            session = "pre-market"
        else:
            after_close = t >= schedule.close(t.date()) if schedule is not None else mins >= RTH_CLOSE_MIN
            session = "post-market" if after_close else "regular"
    out = {
        "symbol": q.symbol, "last": last, "change": change, "change_pct": change_pct,
        "bid": bid, "ask": ask, "mid": mid, "spread_bps": spread_bps,
        "bid_size": q.bid_size, "ask_size": q.ask_size,
        "day": {"open": q.day_open, "high": q.day_high, "low": q.day_low, "prev_close": q.prev_close},
        "volume": q.volume, "turnover": turnover, "turnover_rate_pct": turnover_rate_pct,
        "amplitude_pct": amplitude_pct,
        "last_trade_time": t.isoformat(timespec="seconds") if t is not None else None,
        "session": session,
        "freshness": status,
    }
    # Missing day stats do not prove that the session has not opened: a live snapshot may still
    # carry yesterday's daily bar after today's open, or the market may be closed for a holiday.
    # State only the supplied calendar fact; neither a fixed 09:30 rule nor the last trade's time
    # establishes the current market phase. Its timestamp remains visible above.
    if q.day_open is None and q.prev_close:
        state = ("the regular session is currently open, but" if market_open
                 else "the regular session is currently closed, and")
        out["day_note"] = (f"{state} current-session open/high/low/volume are unavailable. "
                           "`last` is the most recent reported trade; check `last_trade_time`. "
                           "`change_pct` measures it against the prior close.")
    return out


_SUMMARY_MAX = 500   # chars


def news_to_dict(items: list[NewsItem], tz: str = "UTC", *, include_url: bool = True) -> dict:
    """Unified, compact news shape (source-agnostic). `time` is presented in the market's local
    clock (`tz`) for consistency with the observation's market_time — so the agent never mixes
    UTC and ET. `include_url=False` (backtest) drops the url: the network is isolated there, and
    fetching a live page would leak post-publication edits."""
    try:
        zone = ZoneInfo(tz)
    except Exception:
        zone = None
    out = []
    for n in items:
        s = n.summary or ""
        if len(s) > _SUMMARY_MAX:
            s = s[:_SUMMARY_MAX].rstrip() + "…"
        t = n.published_at
        if zone is not None and t is not None:
            t = t.astimezone(zone)
        item = {
            "time": t.isoformat(timespec="minutes") if t else None,
            "title": n.headline, "summary": s,
            "source": n.source, "symbols": list(n.symbols),
        }
        if include_url:
            item["url"] = n.url
        out.append(item)
    return {"items": out}


def account_to_dict(a: Account) -> dict:
    """Return broker balances inclusive of all booked fees; do not subtract fees again."""
    return {
        "cash": round(a.cash, 4),
        "equity": round(a.equity, 4),
        "buying_power": round(a.buying_power, 4),
        "currency": a.currency, "as_of": _iso(a.as_of),
    }


def position_to_dict(p: Position) -> dict:
    return {"symbol": p.symbol, "qty": p.qty, "avg_entry_price": p.avg_entry_price,
            "market_value": p.market_value, "unrealized_pl": p.unrealized_pl,
            "current_price": p.current_price}


def order_to_dict(o: Order) -> dict:
    d = {"id": o.id, "symbol": o.symbol, "side": o.side.value, **order_size_fields(o),
         "status": o.status.value, "order_type": o.order_type.value,
         "filled_qty": o.filled_qty, "filled_avg_price": o.filled_avg_price,
         "submitted_at": _iso(o.submitted_at), "error": o.raw.get("error")}
    # Include fill time and the trigger price of a resting stop.
    if o.filled_at is not None:
        d["filled_at"] = _iso(o.filled_at)
    # Include updated_at for terminal states, even when it equals submitted_at.
    # Omit it for working orders whose state has not changed.
    if o.updated_at is not None and o.status not in (OrderStatus.PENDING, OrderStatus.ACCEPTED):
        d["updated_at"] = _iso(o.updated_at)
    raw = o.raw or {}
    if o.limit_price is not None:
        d["limit_price"] = o.limit_price
    # Preserve the option opening/closing intent in the serialized order.
    for key, out in (("stop_price", "stop_price"), ("trail_percent", "trail_percent"),
                     ("trail_price", "trail_price"), ("tif", "time_in_force"),
                     ("position_intent", "position_intent"), ("group", "group")):
        v = raw.get(key)
        if v is not None:
            # raw may hold the enum itself; emit its VALUE, never "PositionIntent.BUY_TO_OPEN" —
            # an internal class name is not something the agent can echo back on the next order.
            d[out] = v.value if hasattr(v, "value") else v
    # Expose bracket/OTO exit specifications stored on the entry until it fills.
    kids = raw.get("children") or {}
    legs = {k: kids.get(v) for k, v in (("take_profit", "take_profit_limit"),
                                        ("stop_loss", "stop_loss_stop"),
                                        ("stop_loss_limit", "stop_loss_limit"))
            if kids.get(v) is not None}
    if legs:
        # Bracket/OTO exits are specifications until entry fill, so they have no
        # independent order IDs yet. OCO exits are active immediately; choose the
        # status note by order class.
        oco = str(raw.get("order_class") or "").lower() == "oco"
        legs["status"] = ("a fill on one exit cancels the other" if oco
                          else "exits activate after the entry fills")
        d["pending_exits"] = legs
    return d


def _round(v, n):
    return round(v, n) if isinstance(v, (int, float)) else None


def _moneyness(spot, strike, option_type) -> str | None:
    if not (isinstance(spot, (int, float)) and spot > 0):
        return None
    if abs(spot - strike) / spot <= 0.015:
        return "ATM"
    if option_type == "call":
        return "ITM" if spot > strike else "OTM"
    return "ITM" if spot < strike else "OTM"


def days_to_expiry(expiry: str, market_date: date) -> int | None:
    if not expiry:
        return None
    try:
        return (date.fromisoformat(expiry) - market_date).days
    except ValueError:
        return None


def option_contract_to_dict(c: OptionContract, spot: float | None = None, *, market_now: datetime) -> dict:
    """One contract, with derived helpers: `mid`/`spread_pct` from bid/ask, `moneyness`
    (ITM/ATM/OTM vs the underlying `spot`), `dte` (calendar days). Greeks/IV are best-effort —
    null on illiquid contracts with no live indicative quote (deep ITM, 0-DTE), which is itself
    a liquidity signal."""
    bid, ask = c.bid, c.ask
    valid_ba = isinstance(bid, (int, float)) and isinstance(ask, (int, float)) and bid > 0 and ask > 0
    mid = (bid + ask) / 2 if valid_ba else None
    spread_pct = round((ask - bid) / mid * 100, 1) if (valid_ba and mid) else None
    out = {"symbol": c.symbol, "underlying": c.underlying, "type": c.option_type,
           "strike": c.strike, "expiry": c.expiry, "dte": days_to_expiry(c.expiry, market_now.date()),
           "moneyness": _moneyness(spot, c.strike, c.option_type),
           "bid": _round(bid, 3), "ask": _round(ask, 3), "mid": _round(mid, 3),
           "spread_pct": spread_pct, "last": _round(c.last, 3),
           "iv": _round(c.implied_volatility, 4),
           "delta": _round(c.delta, 4), "gamma": _round(c.gamma, 4),
           "theta": _round(c.theta, 4), "vega": _round(c.vega, 4)}
    # Expose option last-trade time and freshness because sparse contracts may
    # retain a last price across several sessions.
    if c.last_trade_ts is not None:
        trade = c.last_trade_ts
        if trade.tzinfo is None:
            trade = trade.replace(tzinfo=market_now.tzinfo)
        out["last_trade_time"] = trade.astimezone(market_now.tzinfo).isoformat(timespec="seconds")
        mins = max(0, int((market_now.timestamp() - trade.timestamp()) // 60))
        out["last_age_min"] = mins
        # Thresholds in MINUTES OF TRADING, not wall-clock: 390 minutes is one full session, so
        # anything past it last printed on an earlier day.
        out["price_freshness"] = ("fresh" if mins <= 5 else "delayed" if mins <= 60
                                  else "stale" if mins < 390 else "prior_session")
    elif c.last is not None:
        out["price_freshness"] = "unknown"
    return out
