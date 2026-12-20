"""TTL-bound paper news cache with one file per category, symbol and UTC start date."""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from .storage import cache_component, read_entry, write_entry

from sortinostreet.core.models import NewsItem
from sortinostreet.data.news_time import as_utc


def _item_to_dict(n: NewsItem) -> dict:
    return {
        "headline": n.headline, "summary": n.summary, "source": n.source,
        "published_at": n.published_at.isoformat(), "url": n.url,
        "symbols": list(n.symbols), "sentiment": n.sentiment,
    }


def _item_from_dict(d: dict) -> NewsItem:
    return NewsItem(
        headline=d.get("headline", ""), summary=d.get("summary", ""),
        source=d.get("source", ""), published_at=datetime.fromisoformat(d["published_at"]),
        url=d.get("url"), symbols=tuple(d.get("symbols") or ()), sentiment=d.get("sentiment"),
    )


def _since_key(since: datetime | None) -> str:
    return "recent" if since is None else as_utc(since).isoformat()


class NewsCache:
    def __init__(self, root: str | Path = ".cache/news", enabled: bool = True) -> None:
        self._root = Path(root)
        self._enabled = enabled

    def _path(self, category: str, symbol: str | None, since: datetime | None) -> Path:
        sub = self._root / cache_component(category)
        if symbol:
            sub = sub / cache_component(symbol.upper())
        name = "recent" if since is None else f"since-{as_utc(since).date()}"
        return sub / f"{name}.json"

    def get(self, category: str, symbol: str | None, since: datetime | None, ttl: float) -> list[NewsItem] | None:
        if not self._enabled:
            return None
        p = self._path(category, symbol, since)
        try:
            blob = read_entry(p)
            # A capped result for a narrower intraday window can omit older stories.
            if blob.get("since") != _since_key(since) or time.time() - float(blob["fetched_at"]) > ttl:
                return None
            return [_item_from_dict(d) for d in blob.get("items", [])]
        except Exception:
            return None

    def set(self, category: str, symbol: str | None, since: datetime | None, items: list[NewsItem]) -> None:
        if not self._enabled:
            return
        p = self._path(category, symbol, since)
        blob = {"fetched_at": time.time(), "since": _since_key(since),
                "items": [_item_to_dict(n) for n in items]}
        write_entry(p, blob)
