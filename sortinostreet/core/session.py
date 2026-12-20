"""Local exchange sessions, independent of the agent's invocation cadence."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16)
RTH_OPEN_MIN = RTH_OPEN.hour * 60 + RTH_OPEN.minute
RTH_CLOSE_MIN = RTH_CLOSE.hour * 60 + RTH_CLOSE.minute


@dataclass(frozen=True)
class TradingSession:
    """One trade date with an inclusive open and exclusive close."""

    trade_date: date
    opens_at: datetime
    closes_at: datetime

    def __post_init__(self):
        if self.opens_at.utcoffset() is None or self.closes_at.utcoffset() is None:
            raise ValueError("session boundaries must be timezone-aware")
        if self.opens_at >= self.closes_at or self.closes_at.date() != self.trade_date:
            raise ValueError(f"invalid session boundaries for {self.trade_date}")

    @classmethod
    def for_date(cls, day: date, tz: ZoneInfo, opening: time = RTH_OPEN,
                 closing: time = RTH_CLOSE) -> TradingSession:
        """Anchor both local times to the trade date, including a prior-evening open."""
        start = day - timedelta(days=1) if opening > closing else day
        return cls(day, datetime.combine(start, opening, tz), datetime.combine(day, closing, tz))

    def contains(self, at: datetime) -> bool:
        return self.opens_at <= at < self.closes_at

    def is_decision(self, at: datetime, interval_min: int) -> bool:
        return self.contains(at) and (at - self.opens_at) % timedelta(minutes=interval_min) == timedelta(0)

    def decision_times(self, interval_min: int) -> Iterator[datetime]:
        if interval_min <= 0:
            raise ValueError("decision_interval_min must be positive")
        step = timedelta(minutes=interval_min)
        at = self.opens_at
        while at < self.closes_at:
            yield at
            at += step
