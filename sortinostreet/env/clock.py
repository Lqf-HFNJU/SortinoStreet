"""RealClock — wall-clock time for paper trading (implements the Clock ABC).

Session facts come from the MarketProfile's MarketCalendar. wait_next_tick() sleeps to the next
`tick` boundary anchored to the session open, or to the next session when the market is shut,
rather than spinning through closed hours. `now_fn` / `sleep_fn` are injectable for tests.
SimClock (backtest, env/sim_clock.py) implements the same ABC over a precomputed grid.
"""
from __future__ import annotations

import os
import random
import time
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from sortinostreet.core.clock import Clock, DEFAULT_POST_CLOSE_LAG_MIN, DEFAULT_PRE_OPEN_LEAD_MIN
from sortinostreet.env.timeutil import parse_duration
from sortinostreet.markets.calendar import MarketCalendar


def _now_local() -> datetime:
    return datetime.now().astimezone()


class RealClock(Clock):
    def __init__(
        self,
        calendar: MarketCalendar,
        tick: str = "5min",
        horizon: str = "1d",
        *,
        market_tz: str | None = None,
        skip_closed: bool = True,
        session_marks: bool = True,
        pre_open_lead_min: int = DEFAULT_PRE_OPEN_LEAD_MIN,
        post_close_lag_min: int = DEFAULT_POST_CLOSE_LAG_MIN,
        now_fn: Callable[[], datetime] = _now_local,
        sleep_fn: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        run_start: datetime | None = None,
    ) -> None:
        self._calendar = calendar
        # Market-local tz for session_date(): a run on a UTC box in the evening is already
        # "tomorrow" server-side while the NYSE session is still today's, and SimClock keys
        # sessions on the market-local date — a mismatch rolls a harness's per-session state
        # (daily memory, first/last-of-session) at the wrong instant. None => raw wall-clock date.
        self._market_tz = market_tz
        self._tick = parse_duration(tick)
        self._horizon = parse_duration(horizon)
        self._skip_closed = skip_closed     # False => tick on cadence even when shut (debug/night)
        # Non-trading decision MARKS: without them wait_next_tick() jumps from "closed" straight
        # to next_open() and paper has no post-close point, while SimClock injects both — the two
        # modes would hand a harness a different daily structure.
        self._session_marks = session_marks
        self._pre_lead = timedelta(minutes=max(0, int(pre_open_lead_min)))
        self._post_lag = timedelta(minutes=max(0, int(post_close_lag_min)))
        self._now_fn = now_fn
        self._sleep_fn = sleep_fn
        # Dedicated RNG so jitter never perturbs the global random stream (which a strategy or a
        # data loader might rely on). Injectable so a test can pin the draw.
        self._rng = rng or random.Random()
        # Anchor session_index and run_span_days to the run start across process
        # restarts. Without an explicit run_start, use the current time.
        self._start = run_start if run_start is not None else now_fn()
        self._deadline = self._start + self._horizon
        self._known_open: datetime | None = None
        self._observed_close: datetime | None = None
        self._post_close_done: datetime | None = None
        self._scheduled_mark: tuple[str, datetime] | None = None
        # A pre-open invocation can finish after the open. Deliver ONE current-time regular
        # decision then; otherwise the strictly-next grid would unnecessarily wait until 09:50.
        # This is consumed when a regular decision is delivered, not a replay of expired ticks.
        self._pre_open_session: datetime | None = None

    def now(self) -> datetime:
        return self._now_fn()

    @property
    def run_start(self) -> datetime:
        return self._start

    @property
    def deadline(self) -> datetime:
        """Original end of the paper episode, including across process restarts."""
        return self._deadline

    def same_regular_window(self, earlier: datetime, current: datetime) -> bool:
        """Whether a previous invocation already used the current session-aligned tick."""
        width = self._tick.total_seconds()
        if current.timestamp() - earlier.timestamp() >= width:
            return False
        return earlier.timestamp() >= self._next_boundary(current).timestamp() - width

    def is_market_open(self) -> bool:
        now = self.now()
        opened = self._calendar.is_open(now)
        if opened and self._session_marks:
            # Remember the session while running it: a slow final model invocation can finish
            # AFTER close+lag, when next_close() already points to tomorrow. Its post-close pass
            # must still run once, even though the wall-clock target has just been missed.
            if self._observed_close is None or now >= self._observed_close:
                self._observed_close = self._calendar.next_close(now)
        return opened

    def next_open(self) -> datetime | None:
        return self._calendar.next_open(self.now())

    def next_close(self) -> datetime | None:
        return self._calendar.next_close(self.now())

    def _next_boundary(self, now: datetime) -> datetime:
        """Next tick strictly after `now`, measured from this session's actual opening instant.

        Thus 20-minute paper decisions are 09:30, 09:50, ... 15:50, including after a late start
        or a slow invocation. The explicitly continuous ignore-hours/24h clock keeps epoch ticks.
        """
        secs = self._tick.total_seconds()
        if self._skip_closed:
            lookup = getattr(self._calendar, "session_open", None)
            opening = lookup(now) if callable(lookup) else None
            if opening is None and self._known_open is not None and self._known_open <= now:
                close = self._calendar.next_close(now)
                if close is not None and self._known_open.date() == close.date():
                    opening = self._known_open
            if opening is not None:
                self._known_open = opening
                elapsed = now.timestamp() - opening.timestamp()
                nxt = opening.timestamp() + (int(elapsed // secs) + 1) * secs
                return datetime.fromtimestamp(nxt, tz=now.tzinfo)
            if self._calendar.next_close(now) is not None:
                raise RuntimeError("Cannot align paper ticks: calendar did not provide session_open")
        epoch = now.timestamp()
        nxt = (int(epoch // secs) + 1) * secs
        return datetime.fromtimestamp(nxt, tz=now.tzinfo)

    def _closed_target(self, now: datetime) -> tuple[datetime, str]:
        if self._session_marks:
            previous = getattr(self._calendar, "prev_close", None)
            close = previous(now) if callable(previous) else None
            if close is None and self._observed_close is not None and self._observed_close <= now:
                close = self._observed_close
            if close is not None and close != self._post_close_done:
                post = close + self._post_lag
                same_day = now.astimezone(close.tzinfo).date() == close.date()
                if now < post or (close == self._observed_close and same_day):
                    # No catch-up trading windows. Only finish the session review when the
                    # model ran across close; a process started overnight does not replay it.
                    self._post_close_done = close
                    return max(now, post), "post_close"
        nxt = self._calendar.next_open(now)
        if nxt is None:
            return now + self._tick, "closed"
        self._known_open = nxt
        pre = nxt - self._pre_lead
        if self._session_marks and now < pre:
            return pre, "pre_open"
        return nxt, "regular"

    def wait_next_tick(self) -> None:
        now = self.now()
        self._scheduled_mark = None
        if now >= self.deadline:
            return
        pre_open_session = self._pre_open_session
        self._pre_open_session = None
        if self._skip_closed and not self.is_market_open():
            target, kind = self._closed_target(now)
        elif (self._skip_closed and pre_open_session is not None
              and pre_open_session <= now
              and now.astimezone(pre_open_session.tzinfo).date() == pre_open_session.date()):
            # The last delivered mark was pre-open, and its work ran across today's opening.
            # Start at the real current time exactly once; following waits use the original
            # session-open anchor. Never fabricate an observation/order timestamp at 09:30.
            target, kind = now, "regular"
        else:
            target = self._next_boundary(now)
            kind = "regular"
            if self._session_marks:
                close = self._calendar.next_close(now)
                if close is not None and now < close <= target:
                    # The final interval may be shorter than tick. Go straight to close+lag,
                    # including when a small tick would otherwise land at close before the lag.
                    target, kind = close + self._post_lag, "post_close"
                    self._post_close_done = close
        if target >= self.deadline:
            self.wait_until(self.deadline)
            return
        if kind in ("pre_open", "post_close"):
            self._scheduled_mark = (kind, target)
        # Subtract instants, not same-ZoneInfo wall times: an overnight/weekend sleep may cross
        # DST, where datetime subtraction would otherwise wake an hour early or late.
        delay = target.timestamp() - now.timestamp()
        if delay > 0:
            self._sleep_fn(delay)
        # Optional jitter spreads concurrent requests after the scheduled tick.
        # Read the setting each tick. Data queries use the actual wake time,
        # while the session anchor and scheduled mark stay fixed.
        jitter = min(self._jitter_sec(), self.deadline.timestamp() - self.now().timestamp())
        if jitter > 0:
            # Do not jitter a tradable decision across the close (or pre-open across the open).
            # The target remains fixed: the next wait recalculates from the session anchor.
            boundary = None
            if kind == "pre_open":
                boundary = self._known_open
            elif kind == "regular" and self._skip_closed:
                boundary = self._calendar.next_close(self.now())
            if boundary is not None:
                jitter = min(jitter, max(0.0, (boundary - self.now()).total_seconds() - 0.001))
            self._sleep_fn(self._rng.uniform(0, jitter))

    @staticmethod
    def _jitter_sec() -> float:
        """Max jitter seconds from PAPER_TICK_JITTER_SEC; 0 (off) when unset or unparseable."""
        try:
            v = float(os.environ.get("PAPER_TICK_JITTER_SEC", "") or 0)
        except ValueError:
            return 0.0
        return v if v > 0 else 0.0

    # ── calendar facts (derived from the calendar, not a fixed grid) ──
    def session_date(self) -> str | None:
        try:
            now = self.now()
            if self._market_tz:
                now = now.astimezone(ZoneInfo(self._market_tz))
            return now.date().isoformat()
        except Exception:
            return None

    def mark_kind(self) -> str:
        now = self.now()
        if self.is_market_open():
            self._pre_open_session = None
            return "regular"
        if not self._session_marks:
            return "closed"
        if self._scheduled_mark is not None:
            kind, target = self._scheduled_mark
            if now >= target and now.astimezone(target.tzinfo).date() == target.date():
                # Preserve the scheduled post-close mark through jitter or a late wake-up.
                if kind == "pre_open":
                    self._pre_open_session = self._calendar.next_open(now)
                return kind
        nxt = self._calendar.next_open(now)
        if nxt is not None and (nxt - now) <= self._pre_lead:
            self._pre_open_session = nxt
            return "pre_open"
        # A post-close mark sits just after the most recent close. `now` is a wall clock and can
        # overshoot the target by scheduling jitter, so allow a grace — capped below one tick so it
        # can't bleed into the following tick on an ignore-hours walk. No prev_close => 'closed'.
        prev_close = getattr(self._calendar, "prev_close", None)
        if callable(prev_close):
            pc = prev_close(now)
            if pc is not None:
                grace = min(60.0, max(0.0, self._tick.total_seconds() - 1.0))
                elapsed = (now - pc).total_seconds()
                if self._post_lag.total_seconds() <= elapsed <= self._post_lag.total_seconds() + grace:
                    self._post_close_done = pc
                    return "post_close"
        return "closed"

    def is_last_decision_of_session(self) -> bool:
        """True when the next tick lands at/after the session close: the day's last tradable window."""
        now = self.now()
        close = self._calendar.next_close(now)
        if close is None or not self._calendar.is_open(now):
            return False
        return self._next_boundary(now) >= close

    # is_first_decision_of_session keeps the base False: wall-clock starts/overshoots need not be
    # exactly on the open, and nothing reads this field. Phase comes from mark_kind and memory
    # rollover from session_date; SimClock can answer exactly from its complete grid.

    def wait_until(self, target) -> None:
        delay = target.timestamp() - self.now().timestamp()
        if delay > 0:
            self._sleep_fn(delay)

    def is_done(self) -> bool:
        return self.now() >= self._deadline

    def run_span_days(self) -> int | None:
        """Count weekdays from the run start through its deadline.

        This horizon estimate excludes weekends but does not account for holidays."""
        if self._horizon.days <= 0:
            return None
        tz = ZoneInfo(self._market_tz) if self._market_tz else None
        start = (self._start.astimezone(tz) if tz else self._start).date()
        end = (self._deadline.astimezone(tz) if tz else self._deadline).date()
        days, d = 0, start
        while d <= end:
            if d.weekday() < 5:
                days += 1
            d += timedelta(days=1)
        return max(1, days)

    def session_index(self) -> int | None:
        """Return the 1-based weekday index measured from the run start.

        Use the same weekend-only calendar as run_span_days. Return None when the horizon
        does not provide a span."""
        if self.run_span_days() is None:
            return None
        tz = ZoneInfo(self._market_tz) if self._market_tz else None
        start = (self._start.astimezone(tz) if tz else self._start).date()
        today = (self.now().astimezone(tz) if tz else self.now()).date()
        # Count weekdays in [start, today]. A run started on a weekend counts its first weekday as 1.
        days, d = 0, start
        while d <= today:
            if d.weekday() < 5:
                days += 1
            d += timedelta(days=1)
        return max(1, days)
