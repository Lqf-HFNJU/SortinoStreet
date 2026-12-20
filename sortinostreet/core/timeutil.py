"""Shared duration parser for configuration cadence strings such as 5min, 1h, and 5d.

EpisodeSpec and the runtime clocks use the same parser so their decision intervals
agree. env.timeutil re-exports this module."""
from __future__ import annotations

import re
from datetime import timedelta

_UNIT = {
    "min": "minutes", "m": "minutes",
    "h": "hours", "hour": "hours", "hours": "hours",
    "d": "days", "day": "days", "days": "days",
}
_RE = re.compile(r"^\s*(\d+)\s*([a-zA-Z]+)\s*$")


def parse_duration(s: str) -> timedelta:
    """'5min' -> 5 minutes, '1h' -> 1 hour, '5d' -> 5 days. Raises on garbage."""
    m = _RE.match(s or "")
    if not m:
        raise ValueError(f"bad duration: {s!r} (expected like '5min', '1h', '5d')")
    n, unit = int(m.group(1)), m.group(2).lower()
    if unit not in _UNIT:
        raise ValueError(f"unknown duration unit in {s!r}; known: {sorted(set(_UNIT))}")
    return timedelta(**{_UNIT[unit]: n})


def duration_minutes(s: str) -> float:
    """Parse a cadence in minutes and raise for an unsupported value.

    Callers handling incomplete run metadata must represent an unknown cadence
    explicitly instead of substituting a default."""
    return parse_duration(s).total_seconds() / 60.0
