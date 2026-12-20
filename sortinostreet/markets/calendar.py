"""MarketCalendar — trading-session truth (open? next open?), per market.

Bound into a MarketProfile (US uses NYSE hours via Alpaca's clock and session calendar).

AlpacaCalendar delegates to Alpaca's `get_clock()`: Alpaca is the actual fill authority in paper,
so "is the market open" must agree with whoever fills the orders — and this needs no holiday
table. AlwaysOpenCalendar is the test / --ignore-market-hours stub.
"""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from datetime import date, datetime
from zoneinfo import ZoneInfo


class MarketCalendar(ABC):
    @abstractmethod
    def is_open(self, dt: datetime) -> bool:
        """Is the market open at `dt`?"""

    @abstractmethod
    def next_open(self, dt: datetime) -> datetime | None:
        """Next session open at/after `dt` (None if unknown)."""

    @abstractmethod
    def next_close(self, dt: datetime) -> datetime | None:
        """Next session close at/after `dt` (None if unknown). RealClock uses it to stop a tick at
        the post-close mark and to answer is_last_decision_of_session(); SimClock reads its close
        off the decision grid instead."""

    def prev_close(self, dt: datetime) -> datetime | None:
        """Most recent session close at/before `dt`, None if unknown — an optional facet only
        backward-looking calendars implement. RealClock labels the post-close review mark with it
        and degrades to a plain 'closed' mark when it is None."""
        return None

    def session_open(self, dt: datetime) -> datetime | None:
        """Open of the session containing `dt`, None when closed or unknown.

        Unlike next_open(), this looks backward while the market is open. A live clock needs
        that anchor to keep its intraday decisions on the same grid as the episode contract.
        Calendars without finite sessions (e.g. AlwaysOpenCalendar) may leave it unknown.
        """
        return None


class AlwaysOpenCalendar(MarketCalendar):
    """24/7 stub — unit tests and degraded fallback; never blocks the loop."""

    def is_open(self, dt: datetime) -> bool:
        return True

    def next_open(self, dt: datetime) -> datetime | None:
        return dt

    def next_close(self, dt: datetime) -> datetime | None:
        return None                       # 24/7: no close boundary

    def prev_close(self, dt: datetime) -> datetime | None:
        return None                       # 24/7: no close boundary


class AlpacaCalendar(MarketCalendar):
    """NYSE sessions via Alpaca's clock endpoint. `get_clock()` reports only the current state
    (is_open / next_open / next_close), so `dt` is treated as 'now' — sound because RealClock only
    ever asks about the present."""

    def __init__(self) -> None:
        key = os.environ.get("ALPACA_API_KEY", "")
        secret = os.environ.get("ALPACA_SECRET_KEY", "")
        paper = os.environ.get("ALPACA_PAPER", "true").lower() != "false"
        from alpaca.trading.client import TradingClient
        from sortinostreet.data.http import install_read_retries
        self._client = TradingClient(key, secret, paper=paper)
        install_read_retries(self._client)
        self._session_cache: dict[date, list[tuple[datetime, datetime]]] = {}

    def is_open(self, dt: datetime) -> bool:
        return bool(self._client.get_clock().is_open)

    def next_open(self, dt: datetime) -> datetime | None:
        return self._client.get_clock().next_open

    def next_close(self, dt: datetime) -> datetime | None:
        return self._client.get_clock().next_close

    def session_open(self, dt: datetime) -> datetime | None:
        """Resolve the current open from Alpaca's actual session calendar, including half days.

        The clock endpoint reports tomorrow's open during today's session. Cache successful
        calendar responses by NEW YORK date so this costs one request per day, not per tick.
        Failed requests are not cached or silently replaced with assumed 09:30 sessions.
        """
        from alpaca.trading.requests import GetCalendarRequest

        tz = ZoneInfo("America/New_York")
        day = dt.astimezone(tz).date()
        if day not in self._session_cache:
            sessions = []
            for session in self._client.get_calendar(GetCalendarRequest(start=day, end=day)) or []:
                opening, closing = session.open, session.close
                if opening.tzinfo is None:
                    opening = opening.replace(tzinfo=tz)
                if closing.tzinfo is None:
                    closing = closing.replace(tzinfo=tz)
                sessions.append((opening, closing))
            self._session_cache[day] = sessions
        return next((opening for opening, closing in self._session_cache[day]
                     if opening <= dt < closing), None)

    def prev_close(self, dt: datetime) -> datetime | None:
        """Most recent session close at/before `dt`. Alpaca's clock endpoint only looks forward, so
        this reads the surrounding sessions from the calendar endpoint and takes the latest close
        <= dt — which is what lets RealClock label the post-close mark as SimClock does."""
        from datetime import timedelta
        from zoneinfo import ZoneInfo
        try:
            from alpaca.trading.requests import GetCalendarRequest
            days = self._client.get_calendar(
                GetCalendarRequest(start=(dt - timedelta(days=7)).date(), end=dt.date()))
        except Exception:
            return None
        best = None
        for d in days or []:
            c = getattr(d, "close", None)
            if c is None:
                continue
            if c.tzinfo is None:                      # Alpaca session times are NYSE-local
                c = c.replace(tzinfo=ZoneInfo("America/New_York"))
            if c <= dt and (best is None or c > best):
                best = c
        return best
