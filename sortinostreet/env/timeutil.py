"""Re-export the shared core duration parser for runtime clocks.

EpisodeSpec and RealClock resolve cadence through the same implementation."""
from __future__ import annotations

from sortinostreet.core.timeutil import duration_minutes, parse_duration

__all__ = ["duration_minutes", "parse_duration"]
