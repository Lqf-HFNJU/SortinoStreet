"""Stateless point-in-time helpers shared by market-data providers.

Convert market-local cutoffs, label and aggregate bars, and filter news by
publication time. Providers retain store and cache state. Paper and backtest
feeds share bar labels and completeness conventions."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from sortinostreet.core.models import Bar, Bars, NewsItem
from sortinostreet.core.session import RTH_CLOSE_MIN, RTH_OPEN_MIN, TradingSession
from sortinostreet.data.news_time import as_utc
from sortinostreet.markets.us_equity_hours import RegularSchedule, equity_trade_date

# Timeframe widths in minutes; None denotes a full regular session.
# Aliases match the tool and paper-feed schemas; unknown timeframes raise.
TIMEFRAME_MIN = {"1min": 1, "5min": 5, "15min": 15, "30min": 30,
                 "1hour": 60, "1h": 60, "2hour": 120, "2h": 120,
                 "1day": None, "1d": None}


def rth_mask(index, schedule: RegularSchedule | None = None):
    """Select regular prints from a sorted, market-local minute tape."""
    if schedule is not None and schedule.sessions:
        import numpy as np
        import pandas as pd

        # Search once per boundary, including half days. A gap in the schedule
        # has no regular session, even if the tape contains a stray trade.
        bounds = pd.DatetimeIndex([
            t for session in schedule.sessions.values() for t in (session.opens_at, session.closes_at)
        ])
        if index.tz is None:
            bounds = bounds.tz_localize(None)
        keep = np.zeros(len(index), dtype=bool)
        for start, end in index.searchsorted(bounds).reshape(-1, 2):
            keep[start:end] = True
        return keep
    mins = index.hour * 60 + index.minute
    regular = (mins >= RTH_OPEN_MIN) & (mins < RTH_CLOSE_MIN)
    return regular & (index.day_of_week < 5)


def equity_day_start(local):
    """Local midnight of the trade date, used to split regular-session rows."""
    import pandas as pd
    return pd.Timestamp(equity_trade_date(local), tz=local.tzinfo)


def prev_session_close(index, values, *, regular_hours: bool = True,
                       schedule: RegularSchedule | None = None, as_of=None):
    """Return the closing value before the requested trade date.

    Inputs are already bounded by as_of. Regular hours select the prior session's
    close; regular_hours=False uses calendar-day boundaries for 24/7 series.
    Return None when the slice has no earlier session."""
    if len(index) == 0:
        return None
    if regular_hours:
        today = equity_day_start(as_of if as_of is not None else index[-1])
        keep = rth_mask(index, schedule)
        index, values = index[keep], values[keep]
    else:
        today = index[-1].normalize()
    prior = values[index < today]
    return float(prior.iloc[-1]) if len(prior) else None


def to_market_cut(as_of, market_tz):
    """as_of -> a tz-naive Timestamp whose CALENDAR DATE is the market-local date.
    Date-only fields (filing_date / macro series dates / profile snapshots / corp
    actions) are calendar dates in the market's timezone. as_of arrives UTC-aware; in
    the ET evening its UTC date is already the NEXT day, so naively stripping the UTC
    clock digits would let a filing/macro value dated "tomorrow (ET)" leak in a day
    early. Converting to market_tz BEFORE stripping keeps the comparison on the market
    calendar (no cross-midnight lookahead)."""
    import pandas as pd
    ts = pd.Timestamp(as_of)
    if ts.tz is not None:
        ts = ts.tz_convert(market_tz).tz_localize(None)
    return ts


def to_market_index(df, market_tz):
    """Expose a UTC-stored bar frame in the MARKET timezone, so every downstream
    comparison (df.index <= as_of) and displayed timestamp is market-local. as_of also
    arrives market-tz-aware (SimClock.now()), so this is aware-vs-aware (same instant,
    correct) and .date() means the market's calendar day. tz is config-driven
    (market_tz <- profile.timezone), never hardcoded. Mutates and returns df."""
    import pandas as pd
    if df.index.tz is None:
        df.index = pd.to_datetime(df.index, utc=True)
    df.index = df.index.tz_convert(market_tz)
    return df


def timeframe_minutes(timeframe: str) -> int | None:
    if not isinstance(timeframe, str) or timeframe.lower() not in TIMEFRAME_MIN:
        raise ValueError(f"unknown timeframe {timeframe!r}; valid: {sorted(TIMEFRAME_MIN)}")
    return TIMEFRAME_MIN[timeframe.lower()]


def _bucket_offset(minute_of_day, width):
    """Minutes from the regular open, for both a tape and a single live print."""
    return 0 if width is None else (minute_of_day - RTH_OPEN_MIN) // width * width


def _bucket_end(start, close, width):
    return close if width is None else min(close, start + timedelta(minutes=width))


def resample_ohlcv(df, timeframe: str, disk_tf: str, *, schedule: RegularSchedule | None = None,
                   visible_until: datetime | None = None):
    """Group start-labelled bars by regular session, using an exclusive observation boundary.

    Only a completed source bar contributes. A coarse bucket can remain open, and
    a bucket with sparse trades closes on time even if its last minute had no print.
    """
    import pandas as pd

    width, source = timeframe_minutes(timeframe), timeframe_minutes(disk_tf)
    if source is None or (width is not None and width % source):
        raise ValueError(f"cannot aggregate {disk_tf} bars into {timeframe} bars")
    if df.empty:
        return df
    if not df.index.is_monotonic_increasing or not df.index.is_unique:
        raise ValueError("bar labels must be unique and chronological")
    if visible_until is not None:
        df = df.iloc[:df.index.searchsorted(visible_until - timedelta(minutes=source), side="right")]
    rth = df[rth_mask(df.index, schedule)]
    if rth.empty:
        return rth
    if width == source:
        agg = rth.copy()
    else:
        # Anchor each session independently. No prints from adjacent sessions
        # enter the truncated final bucket, including on early-close days.
        minutes = rth.index.hour * 60 + rth.index.minute
        offset = _bucket_offset(minutes, width)
        keys = rth.index.normalize() + pd.to_timedelta(RTH_OPEN_MIN + offset, unit="m")
        agg = rth.groupby(keys).agg(open=("open", "first"), high=("high", "max"),
                                    low=("low", "min"), close=("close", "last"),
                                    volume=("volume", "sum"))
        agg.index.name = df.index.name

    start = agg.index[-1]
    close = (schedule.close(start.date()) if schedule is not None else
             start.normalize() + pd.Timedelta(minutes=RTH_CLOSE_MIN))
    end = _bucket_end(start, close, width)
    boundary = visible_until if visible_until is not None else rth.index[-1] + timedelta(minutes=source)
    agg.attrs["bar_minutes"] = int((end - start).total_seconds() // 60)
    agg.attrs["complete"] = bool(boundary >= end)
    return agg


def market_bars(df, symbol: str, timeframe: str, lookback: int, *, as_of: datetime,
                visible_until: datetime, schedule: RegularSchedule | None, source: str = "1min") -> Bars:
    """Both feeds truncate by output bar count only after session filtering and aggregation."""
    agg = resample_ohlcv(df, timeframe, source, schedule=schedule, visible_until=visible_until)
    bars = [Bar(timestamp=r.Index.to_pydatetime(), open=r.open, high=r.high, low=r.low,
                close=r.close, volume=r.volume, vwap=getattr(r, "vwap", None),
                trade_count=getattr(r, "trade_count", None)) for r in agg.tail(lookback).itertuples()]
    return Bars(symbol=symbol, timeframe=timeframe, bars=bars, as_of=as_of,
                last_bar_complete=agg.attrs.get("complete"), bar_minutes=agg.attrs.get("bar_minutes"))


def with_current_minute(history: Bars, current: Bar, session: TradingSession, lookback: int) -> Bars:
    """Append a fresh partial minute to a copy of the completed-minute history."""
    label = history.as_of.astimezone(session.opens_at.tzinfo).replace(second=0, microsecond=0)
    if current.timestamp != label or not session.contains(label):
        raise ValueError("live print outside the current regular minute")
    width = timeframe_minutes(history.timeframe)
    offset = _bucket_offset(label.hour * 60 + label.minute, width)
    start = session.opens_at + timedelta(minutes=offset)
    end = _bucket_end(start, session.closes_at, width)
    bars = list(history.bars)
    if bars and bars[-1].timestamp == start:
        # The cached bucket ends just before the current minute. Only the
        # current call's partial volume belongs in the result.
        prior = bars.pop()
        latest = Bar(start, prior.open, max(prior.high, current.high), min(prior.low, current.low),
                     current.close, prior.volume + current.volume)
    elif width == 1:
        latest = replace(current, timestamp=start)
    else:
        latest = Bar(start, current.open, current.high, current.low, current.close, current.volume)
    bars.append(latest)
    return replace(history, bars=bars[-lookback:], last_bar_complete=False, current_minute="included",
                   bar_minutes=int((end - start).total_seconds() // 60))


def news_pit_filter(rows, as_of, since, limit, *, macro_only=False) -> list[NewsItem]:
    """Return published and available articles, newest-first, up to `limit`.

    Both timestamps are required. `since` applies to publication time and
    `as_of` bounds the availability of each revision.
    `macro_only` selects privately classified macro articles.
    """
    import math
    from sortinostreet.data.providers.newsmerge import norm_title

    hi = as_utc(as_of).timestamp()
    lo = as_utc(since).timestamp() if since is not None else None
    def visible(row):
        published = row.get("published_at")
        available = row.get("available_at")
        valid = all(type(value) in (int, float) and math.isfinite(value) and value > 0
                    for value in (published, available))
        return (valid and published <= available <= hi
                and (lo is None or published >= lo))

    kept = [r for r in rows if visible(r)]
    # Use the newest visible revision of each article before applying its macro label.
    kept.sort(key=lambda r: (r["available_at"], r["published_at"]), reverse=True)
    articles, selected = set(), []
    for row in kept:
        identifier = row.get("provider_id") or row.get("url")
        identity = (row["provider"], identifier) if row.get("provider") and identifier else None
        if identity:
            if identity in articles:
                continue
            articles.add(identity)
        if not macro_only or row.get("is_macro") is True:
            selected.append(row)
    kept = sorted(selected, key=lambda r: (r["published_at"], r["available_at"]), reverse=True)
    # Deduplicate before applying the limit so repeated stories occupy one slot.
    seen: set = set()
    out: list[NewsItem] = []
    for r in kept:
        if len(out) >= limit:
            break
        key = norm_title(r.get("headline", ""))
        if key:
            if key in seen:
                continue
            seen.add(key)
        out.append(NewsItem(headline=r.get("headline", ""), summary=r.get("summary", ""),
                            source=r.get("source", ""),
                            published_at=datetime.fromtimestamp(r["published_at"], tz=timezone.utc),
                            url=r.get("url"), symbols=tuple(r.get("symbols", []))))
    return out
