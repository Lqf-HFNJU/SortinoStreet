"""US stock and ETF trade dates for the consolidated tape, in New York time.

https://massive.com/blog/us-equities-move-to-23-5-trading
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from sortinostreet.core.session import RTH_CLOSE, RTH_OPEN, TradingSession


_ET = ZoneInfo("America/New_York")
_FIRST_OVERNIGHT_DATE = date(2026, 12, 7)
_OVERNIGHT_OPEN = time(21)
_PREMARKET_OPEN = time(4)
_AFTER_HOURS_CLOSE = time(20)
_DAY = timedelta(days=1)


class RegularSchedule:
    """Regular sessions in exchange time, including holiday and early-close boundaries."""

    def __init__(self, tz: ZoneInfo, sessions: dict[date, TradingSession]):
        self.tz = tz
        self.sessions = dict(sorted(sessions.items()))
        self.overrides = tuple(s for s in self.sessions.values() if s.closes_at.time() != RTH_CLOSE)

    @classmethod
    def from_manifest(cls, manifest: dict, market_tz: str) -> RegularSchedule:
        """Only standalone tapes without calendar metadata use fixed hours."""
        acquisition = manifest.get("acquisition", {})
        if not isinstance(acquisition, dict) or not isinstance(acquisition.get("plan", {}), dict):
            raise ValueError("invalid dataset acquisition plan")
        plan = acquisition.get("plan", {})
        if "sessions" not in plan:
            if "evaluation_sessions" in plan or "warmup_sessions" in plan:
                raise ValueError("dataset plan is missing its calendar")
            return cls(ZoneInfo(market_tz), {})
        return cls.from_rows(plan["sessions"], market_tz)

    @classmethod
    def from_rows(cls, rows: list[dict], market_tz: str) -> RegularSchedule:
        """Normalize exchange instants before comparing or using session bounds."""
        tz = ZoneInfo(market_tz)
        if not isinstance(rows, list) or not rows:
            raise ValueError("dataset calendar must contain regular sessions")
        sessions = {}
        for i, row in enumerate(rows):
            try:
                day = date.fromisoformat(row["date"])
                start, end = (datetime.fromisoformat(row[key]) for key in ("open", "close"))
            except (KeyError, TypeError, ValueError):
                raise ValueError(f"invalid date or timestamp in dataset calendar row {i}") from None
            if start.utcoffset() is None or end.utcoffset() is None:
                raise ValueError("dataset session times must include a time zone")
            session = TradingSession(day, start.astimezone(tz), end.astimezone(tz))
            if (day.isoformat() != row["date"] or day in sessions or day.weekday() >= 5
                    or session.opens_at.date() != day
                    or session.opens_at.time() != RTH_OPEN or session.closes_at.time() > RTH_CLOSE
                    or session.closes_at.second or session.closes_at.microsecond
                    or ("evaluation" in row and type(row["evaluation"]) is not bool)):
                raise ValueError(f"invalid regular session in dataset for {day}")
            sessions[day] = session
        return cls(tz, sessions)

    def session(self, day: date) -> TradingSession | None:
        if self.sessions:
            return self.sessions.get(day)
        return TradingSession.for_date(day, self.tz) if day.weekday() < 5 else None

    def close(self, day: date) -> datetime:
        """Contract expirations may fall beyond the dataset's last session."""
        session = self.sessions.get(day)
        return session.closes_at if session else datetime.combine(day, RTH_CLOSE, self.tz)

    def trade_date(self, instant: datetime) -> date:
        """The regular ledger rolls at local midnight, independently of the full data tape."""
        return instant.astimezone(self.tz).date()

    def rollover(self, day: date) -> datetime:
        """Apply corporate actions before the first observation of this trade date."""
        return datetime.combine(day, time.min, self.tz)


@lru_cache(maxsize=8)
def sessions_between(first: date, last: date, market_tz: str) -> tuple[TradingSession, ...]:
    """Exchange sessions over an inclusive date range, including early closes."""
    import exchange_calendars

    tz = ZoneInfo(market_tz)
    # Pad both ends so that even a holiday-only request can build a calendar.
    calendar = exchange_calendars.get_calendar(
        "XNYS", start=(first - 7 * _DAY).isoformat(), end=(last + 7 * _DAY).isoformat())
    rows = calendar.schedule.loc[first.isoformat():last.isoformat()]
    return tuple(TradingSession(row.Index.date(), row.open.to_pydatetime().astimezone(tz),
                                row.close.to_pydatetime().astimezone(tz)) for row in rows.itertuples())


def recent_sessions(day: date, market_tz: str) -> tuple[TradingSession, ...]:
    """The longest tool request covers 500 daily bars, possibly before today's open."""
    return sessions_between(day - 3 * 365 * _DAY, day, market_tz)[-502:]


def overnight_bounds(day: date) -> tuple[datetime, datetime] | None:
    """Return the overnight window leading into a trade date, if applicable."""
    if day < _FIRST_OVERNIGHT_DATE:
        return None
    return (datetime.combine(day - _DAY, _OVERNIGHT_OPEN, _ET),
            datetime.combine(day, _PREMARKET_OPEN, _ET))


def equity_bar_bounds(start: str, end: str) -> tuple[datetime, datetime]:
    """Inclusive trade dates as a half-open window, including extended hours."""
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first > last:
        raise ValueError("equity bar dates must be ordered")
    overnight = overnight_bounds(first)
    lo = overnight[0] if overnight else datetime.combine(first, time.min, _ET)
    if last >= _FIRST_OVERNIGHT_DATE:
        hi = datetime.combine(last, _AFTER_HOURS_CLOSE, _ET)
    elif last == _FIRST_OVERNIGHT_DATE - _DAY:
        # A chunk ending on Sunday must leave the first overnight to Monday.
        hi = datetime.combine(last, _OVERNIGHT_OPEN, _ET)
    else:
        hi = datetime.combine(last + _DAY, time.min, _ET)
    return lo, hi


def equity_trade_date(local: datetime) -> date:
    """Assign an observed New York timestamp to its trade date."""
    day = local.date()
    if day >= _FIRST_OVERNIGHT_DATE - _DAY and local.time() >= _OVERNIGHT_OPEN:
        return day + _DAY
    return day


def in_equity_pause(index):
    """Identify the daily break inside a multi-day stock or ETF response."""
    local = index.tz_convert(_ET)
    hour = local.hour
    return ((local >= datetime.combine(_FIRST_OVERNIGHT_DATE, _AFTER_HOURS_CLOSE, _ET))
            & (hour >= _AFTER_HOURS_CLOSE.hour) & (hour < _OVERNIGHT_OPEN.hour))


def is_overnight(local: datetime) -> bool:
    """Classify an observed New York print without inferring market availability."""
    return (equity_trade_date(local) >= _FIRST_OVERNIGHT_DATE
            and (local.time() >= _OVERNIGHT_OPEN or local.time() < _PREMARKET_OPEN))
