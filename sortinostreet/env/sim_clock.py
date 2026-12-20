"""Replay market observations and account cutoffs on one checkpointable cursor.

A tradable point consumes the minute labelled by the decision. The next point
can be another decision or a review. Reviews observe the market at their own
time while the ledger stops at the session close, even when the tape is sparse.
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

from sortinostreet.core.clock import Clock, DEFAULT_POST_CLOSE_LAG_MIN, DEFAULT_PRE_OPEN_LEAD_MIN
from sortinostreet.core.session import RTH_CLOSE, RTH_OPEN, RTH_OPEN_MIN, TradingSession
from sortinostreet.markets.us_equity_hours import RegularSchedule, equity_trade_date


def _session_day(local: datetime, market_tz: str | None):
    return equity_trade_date(local) if market_tz == "America/New_York" else local.date()


class SimClock(Clock):
    def __init__(self, grid: list[datetime], *, calendar=None, closed: set | None = None,
                 market_tz: str | None = None,
                 sessions: dict[datetime, TradingSession] | None = None,
                 session_marks: bool = True) -> None:
        if not grid:
            raise ValueError("SimClock: empty grid (no bar timestamps in store for the range)")
        self._grid = tuple(grid)           # snapshot the sorted decision times and boundaries
        self._i = 0
        self._calendar = calendar          # optional; market-open derived from grid if None
        self._closed = frozenset(closed or ())  # non-trading marks in the grid
        self._market_tz = market_tz        # from_store threads profile.timezone here; None for a
                                           # bare direct grid (see _local_date)
        self._sessions = dict(sessions or {})
        self._session_marks = session_marks
        self._decisions_by_day = {}
        # Equal-sized grids can differ in just a plan or review timestamp.
        # Compute this once because each simulated step snapshots the clock.
        digest = sha256()
        for stamp in self._grid:
            is_closed = stamp in self._closed
            digest.update(stamp.isoformat().encode("ascii"))
            digest.update(b"C" if is_closed else b"R")
            if stamp in self._sessions:
                session = self._sessions[stamp]
                digest.update(session.trade_date.isoformat().encode("ascii"))
                digest.update(session.closes_at.isoformat().encode("ascii"))
                digest.update(b"M" if session_marks else b"-")
            decisions = self._decisions_by_day.setdefault(self._local_date(stamp), [])
            if not is_closed:
                decisions.append(stamp)
        self._grid_digest = digest.hexdigest()
        self._day_numbers = {day: i for i, day in enumerate(sorted(self._decisions_by_day), 1)}

    @classmethod
    def from_store(cls, store_dir: str, universe: list[str], timeframe: str = "",
                   *, start: str = "", end: str = "", calendar=None,
                   regular_hours_only: bool = True, market_tz: str = "America/New_York",
                   decision_interval_min: int = 5, with_session_boundaries: bool = True,
                   premarket_lead_min: int = DEFAULT_PRE_OPEN_LEAD_MIN,
                   postmarket_lag_min: int = DEFAULT_POST_CLOSE_LAG_MIN,
                   schedule: RegularSchedule | None = None) -> "SimClock":
        """Sample available prints on the regular grid; raw tape mode is for data inspection."""
        import pandas as pd
        from sortinostreet.data.store import Store
        if decision_interval_min <= 0:
            raise ValueError("decision_interval_min must be positive")
        store = Store(store_dir)
        manifest = (store.read_manifest() or {}) if not timeframe or schedule is None else {}
        timeframe = timeframe or manifest.get("frequency", "1min")
        stamps = set()
        for sym in universe:
            df = store.read_df(store.bars(sym, timeframe))
            if df is not None:
                stamps.update(pd.to_datetime(df.index, utc=True).to_pydatetime())
        first = pd.Timestamp(start).date() if start else None
        last = pd.Timestamp(end).date() if end else None
        tz = ZoneInfo(market_tz)
        def in_range(day):
            return (first is None or day >= first) and (last is None or day <= last)

        if not regular_hours_only:
            local = (t.astimezone(tz) for t in stamps)
            raw = sorted(t for t in local if in_range(_session_day(t, market_tz))
                         and (t.hour * 60 + t.minute - RTH_OPEN_MIN) % decision_interval_min == 0)
            return cls(raw, calendar=calendar, market_tz=market_tz)

        schedule = schedule or RegularSchedule.from_manifest(manifest, market_tz)
        # Use declared sessions even when a day has no data. In a standalone
        # tape without calendar metadata, infer days from regular prints only.
        days = set(schedule.sessions)
        if not days:
            local = (t.astimezone(tz) for t in stamps)
            days = {t.date() for t in local if RTH_OPEN <= t.time() < RTH_CLOSE}
        sessions = (schedule.session(day) for day in sorted(days) if in_range(day))
        return cls.from_sessions((s for s in sessions if s is not None), stamps,
                                 decision_interval_min=decision_interval_min,
                                 premarket_lead_min=premarket_lead_min,
                                 postmarket_lag_min=postmarket_lag_min,
                                 with_session_boundaries=with_session_boundaries,
                                 market_tz=market_tz, calendar=calendar)

    @classmethod
    def from_sessions(cls, sessions: Iterable[TradingSession], stamps: set[datetime], *,
                      decision_interval_min: int, market_tz: str = "America/New_York",
                      premarket_lead_min: int = DEFAULT_PRE_OPEN_LEAD_MIN,
                      postmarket_lag_min: int = DEFAULT_POST_CLOSE_LAG_MIN,
                      with_session_boundaries: bool = True, calendar=None) -> "SimClock":
        """Each session owns its plan, decision grid and closing valuation.

        Only decisions require a print. A close is always scheduled after the
        final available decision, including when the harness skips reviews.
        """
        if with_session_boundaries and (premarket_lead_min < 1 or postmarket_lag_min < 0):
            raise ValueError("invalid planning or review offset")
        points: dict[datetime, TradingSession] = {}
        closed = set()
        previous_end = None
        for session in sessions:
            decisions = [t for t in session.decision_times(decision_interval_min) if t in stamps]
            if not decisions:
                raise ValueError(f"No decision bars on {session.trade_date} at "
                                 f"{decision_interval_min}-minute intervals. Check coverage and cadence.")
            marks = [session.closes_at]
            if with_session_boundaries:
                marks = [session.opens_at - timedelta(minutes=premarket_lead_min),
                         session.closes_at + timedelta(minutes=postmarket_lag_min)]
            if previous_end and min(marks[0], session.opens_at) <= previous_end:
                raise ValueError("adjacent session windows overlap")
            previous_end = marks[-1]
            points.update(dict.fromkeys(decisions, session))
            points.update(dict.fromkeys(marks, session))
            closed.update(marks)
        return cls(sorted(points), calendar=calendar, closed=closed, market_tz=market_tz,
                   sessions=points, session_marks=with_session_boundaries)

    @property
    def session_overrides(self) -> tuple:
        """Publish exceptional hours without exposing which decision bars were missing."""
        return tuple((s.trade_date.isoformat(), s.opens_at.isoformat(), s.closes_at.isoformat())
                     for s in dict.fromkeys(self._sessions.values())
                     if s != TradingSession.for_date(s.trade_date, s.opens_at.tzinfo))

    def _cutoff(self, stamp: datetime) -> datetime:
        session = self._sessions.get(stamp)
        return min(stamp, session.closes_at) if session else stamp

    def settlement_at(self) -> datetime:
        """Account timestamp, stable through the review and end-of-grid cursor."""
        return self._cutoff(self.now())

    def now(self) -> datetime:
        return self._grid[min(self._i, len(self._grid) - 1)]

    def is_market_open(self) -> bool:
        if self.is_done() or self.now() in self._closed:
            return False
        if self._calendar is not None:
            return self._calendar.is_open(self.now())
        return True

    def next_open(self) -> datetime | None:
        # next OPEN (non-closed) grid point strictly after the cursor
        for t in self._grid[self._i + 1:]:
            if t not in self._closed:
                return t
        return None

    def next_close(self) -> datetime | None:
        session = self._sessions.get(self.now())
        if session is not None:
            return session.closes_at
        # A raw tape has no scheduled close.
        same = self._regular_of_day(self.now())
        return same[-1] if same else None

    def wait_next_tick(self) -> None:
        self._i = min(self._i + 1, len(self._grid))

    # ── calendar facts (exact here: the grid + closed set are known up front) ──
    def _local_date(self, t):
        if t in self._sessions:
            return self._sessions[t].trade_date
        # Grids supplied directly may use a different timezone.
        if self._market_tz:
            try:
                return _session_day(t.astimezone(ZoneInfo(self._market_tz)), self._market_tz)
            except Exception:
                return t.date()
        return t.date()

    def _regular_of_day(self, t) -> list:
        """The tradable grid points sharing t's trade date, in order."""
        return self._decisions_by_day.get(self._local_date(t), [])

    def session_date(self) -> str | None:
        if self._i >= len(self._grid):
            return None
        return self._local_date(self.now()).isoformat()

    def mark_kind(self) -> str:
        if self._i >= len(self._grid):
            return "closed"
        cur = self.now()
        if cur not in self._closed:
            return "regular"
        if not self._session_marks:
            return "closed"
        reg = self._regular_of_day(cur)
        if not reg:
            return "closed"                       # a closed day with no tradable points
        return "pre_open" if cur < reg[0] else "post_close"

    def is_first_decision_of_session(self) -> bool:
        if self._i >= len(self._grid):
            return False
        cur = self.now()
        reg = self._regular_of_day(cur)
        return bool(reg) and cur == reg[0]

    def is_last_decision_of_session(self) -> bool:
        if self._i >= len(self._grid):
            return False
        cur = self.now()
        reg = self._regular_of_day(cur)
        return bool(reg) and cur == reg[-1]

    def wait_until(self, target: datetime) -> None:
        # jump the cursor to the first grid point >= target (no sleep).
        while self._i < len(self._grid) and self._grid[self._i] < target:
            self._i += 1

    def is_done(self) -> bool:
        return self._i >= len(self._grid)

    def run_span_days(self) -> int | None:
        """Distinct trading days covered by the decision grid (start to finish)."""
        return len(self._day_numbers) or None

    def session_index(self) -> int | None:
        """1-based position of now()'s trading day among the grid's days."""
        return self._day_numbers.get(self._local_date(self.now()))

    # ── checkpoint / resume ────────────────────────────────────────────────────
    def state(self) -> dict:
        """Bind the cursor to all decision times and non-trading marks."""
        return {"i": self._i, "grid_len": len(self._grid), "grid_digest": self._grid_digest}

    def restore(self, state: dict) -> None:
        self.validate_checkpoint(state)
        self._i = state["i"]

    def validate_checkpoint(self, state: dict, *, expected_time=None) -> None:
        """Validate a saved cursor without moving it or inventing a settlement cutoff."""
        if not isinstance(state, dict):
            raise ValueError("SimClock checkpoint must be an object")
        if type(state.get("grid_len")) is not int or state["grid_len"] != len(self._grid):
            raise ValueError(
                f"SimClock.restore: grid length mismatch (checkpoint {state.get('grid_len')} "
                f"vs current {len(self._grid)}) — the dataset/window/config changed; cannot resume")
        if "grid_digest" in state and state["grid_digest"] != self._grid_digest:
            raise ValueError("SimClock.restore: decision times or session marks changed; cannot resume")
        index = state.get("i")
        if type(index) is not int or not 0 <= index <= len(self._grid):
            raise ValueError("SimClock checkpoint cursor must be an integer within its grid")
        if expected_time is not None:
            try:
                cutoff = datetime.fromisoformat(expected_time)
            except (TypeError, ValueError) as exc:
                raise ValueError("SimClock checkpoint requires a valid reconciliation cutoff") from exc
            if cutoff.tzinfo is None or cutoff.utcoffset() is None:
                raise ValueError("SimClock reconciliation cutoff must be timezone-aware")
            if self._cutoff(self._grid[min(index, len(self._grid) - 1)]) != cutoff:
                raise ValueError("SimClock checkpoint cursor disagrees with reconciliation cutoff")
