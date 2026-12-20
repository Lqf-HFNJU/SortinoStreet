"""FundamentalsCache — tiered, browsable on-disk cache for fundamentals sections.

One JSON file per (symbol, section), so a downloaded fundamentals corpus is
inspectable on disk:

    .cache/fundamentals/<SYMBOL>/<section>.json    # {"fetched_at": epoch, "data": {...}}

Sections change slowly, so TTLs are long (hours→a day; per-section, set by the
caller). FRESHNESS semantics (paper: as_of ≈ now); disabled outside paper.
"""
from __future__ import annotations

import time
from pathlib import Path

from .storage import cache_component, read_entry, write_entry


class FundamentalsCache:
    def __init__(self, root: str | Path = ".cache/fundamentals", enabled: bool = True) -> None:
        self._root = Path(root)
        self._enabled = enabled

    def _path(self, symbol: str, section: str) -> Path:
        return self._root / cache_component(symbol.upper()) / (cache_component(section) + ".json")

    def get(self, symbol: str, section: str, ttl: float):
        if not self._enabled:
            return None
        p = self._path(symbol, section)
        try:
            blob = read_entry(p)
            if not blob or (time.time() - float(blob["fetched_at"])) > ttl:
                return None
            return blob.get("data")
        except Exception:
            return None

    def set(self, symbol: str, section: str, data) -> None:
        if not self._enabled:
            return
        p = self._path(symbol, section)
        write_entry(p, {"fetched_at": time.time(), "data": data})
