"""Clock interface for paper and simulated decision time.

RealClock uses wall time and sleeps until the next decision boundary. SimClock
advances over a configured grid without sleeping. Every data tool uses now()
as its as_of boundary."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime


# Non-trading windows, in minutes relative to the regular session.
DEFAULT_PRE_OPEN_LEAD_MIN = 15
DEFAULT_POST_CLOSE_LAG_MIN = 5


def settlement_time(clock: Clock) -> datetime:
    """Ledger cutoff for this observation. Live accounts follow wall time."""
    return getattr(clock, "settlement_at", clock.now)()


class Clock(ABC):
    @abstractmethod
    def now(self) -> datetime:
        """Current in-universe time. This value becomes the `as_of` for every
        MarketData call this window — the lookahead boundary."""

    def settlement_at(self) -> datetime:
        """Account cutoff for this observation. Replay clocks may stop at the close."""
        return self.now()

    @abstractmethod
    def is_market_open(self) -> bool:
        """Is the market open at now()? (delegates to a MarketCalendar)."""

    def next_open(self) -> datetime | None:
        """Next session open at/after now() (None if unknown). Default None for
        clocks without a calendar (override in RealClock/SimClock)."""
        return None

    def next_close(self) -> datetime | None:
        """Return the session close reported by this clock, or None if unknown."""
        return None

    @abstractmethod
    def wait_next_tick(self) -> None:
        """Wait for the next decision time in paper mode or advance the replay grid."""

    def wait_until(self, target: datetime) -> None:
        """Advance to the target time if the clock supports explicit scheduling."""
        return None

    @abstractmethod
    def is_done(self) -> bool:
        """Has the evaluation horizon been reached?"""

    def run_span_days(self) -> int | None:
        """Approximate number of trading days this run spans, start to finish, so the
        agent can size its holding horizon. None if the clock can't bound it. Override
        in RealClock (from horizon) / SimClock (from the decision grid)."""
        return None

    def session_index(self) -> int | None:
        """Return the current trading day of the run, starting at 1, or None if unknown.

        Together with run_span_days, this locates the session within the evaluation horizon."""
        return None

    # Harnesses use session dates and decision marks to determine their phases.
    def session_date(self) -> str | None:
        """Return the session date as YYYY-MM-DD, or None if unknown."""
        return None

    def mark_kind(self) -> str:
        """Classify this window as regular, pre_open, post_close or closed.

        Clocks without planning and review marks report only regular or closed."""
        return "regular" if self.is_market_open() else "closed"

    def is_first_decision_of_session(self) -> bool:
        """Is now() the first REGULAR decision point of its session? False if unknown."""
        return False

    def is_last_decision_of_session(self) -> bool:
        """Return True at the last regular decision of the session if known."""
        return False

