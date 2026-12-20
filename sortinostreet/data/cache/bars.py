"""A disk cache for paper-market bars, keyed by the provider request."""
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
import time

from sortinostreet.core.models import Bar, Bars
from .storage import cache_component, read_entry, write_entry


class BarsCache:
    def __init__(self, root: str | Path = ".cache/data", enabled: bool = True) -> None:
        self._root = Path(root)
        self._enabled = enabled

    def get(self, key: str, ttl: float) -> Bars | None:
        if not self._enabled or ttl <= 0:
            return None
        entry = read_entry(self._root / (cache_component(key) + ".json"))
        try:
            if time.time() - entry["fetched_at"] > ttl:
                return None
            record = entry["data"]
            bars = [Bar(**{**row, "timestamp": datetime.fromisoformat(row["timestamp"])})
                    for row in record["bars"]]
            return Bars(**{**record, "bars": bars, "as_of": datetime.fromisoformat(record["as_of"])})
        except (KeyError, TypeError, ValueError, OverflowError):
            return None

    def set(self, key: str, value: Bars) -> None:
        if self._enabled:
            write_entry(self._root / (cache_component(key) + ".json"),
                        {"fetched_at": time.time(), "data": asdict(value)})
