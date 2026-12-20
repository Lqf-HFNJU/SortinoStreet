"""newsmerge — cross-source news dedup/sort, shared by the news feeds.

A merged multi-source news list needs the same two operations wherever it's built:
normalise each headline so the same wire story from two publishers collapses to one,
and return newest-first. Stateless functions (no provider state), so both the live
and any future merged feed can call them by composition.
"""
from __future__ import annotations

import re

from sortinostreet.core.models import NewsItem

# Remove only known publisher attributions from syndicated headlines.
# Retain unknown suffixes, which may identify tickers or distinct issues.
_PUBLISHERS = (
    "reuters", "reuters exclusive", "bloomberg", "bloomberg news", "wsj", "wsj exclusive",
    "wall street journal", "the wall street journal", "financial times", "ft", "cnbc", "axios",
    "the information", "washington post", "the washington post", "politico", "ny times",
    "new york times", "the new york times", "nikkei asia", "nikkei", "al arabiya", "barron's",
    "barrons", "marketwatch", "yahoo finance", "yahoo", "benzinga", "zacks", "seeking alpha",
    "the motley fool", "motley fool", "investopedia", "fortune", "forbes", "business insider",
    "cnn", "cnn business", "the guardian", "ap", "associated press", "the economist",
    "fox business", "investor's business daily", "tipranks", "gurufocus",
)
_SOURCE_SUFFIX = re.compile(
    r"\s+[-–|]\s+(?:" + "|".join(re.escape(p) for p in sorted(_PUBLISHERS, key=len, reverse=True))
    + r")\s*$")
# \w preserves letters from all writing systems during normalization.
_TITLE_STRIP = re.compile(r"[^\w ]|_")


def norm_title(t: str) -> str:
    """Normalise a headline for cross-source dedup: lowercase, drop a trailing
    ' - Source' attribution, strip punctuation, collapse whitespace. Identical normalised
    titles = the same wire story republished. Fuzzy matching is NOT used — it false-merges
    template headlines."""
    t = (t or "").lower().strip()
    t = _SOURCE_SUFFIX.sub("", t)
    t = _TITLE_STRIP.sub("", t)
    return re.sub(r"\s+", " ", t).strip()


def dedup_sort(items: list[NewsItem]) -> list[NewsItem]:
    """Newest-first; drop cross-source dups by normalised title (see norm_title)."""
    seen, out = set(), []
    for n in sorted(items, key=lambda x: x.published_at, reverse=True):
        key = norm_title(n.headline)
        # An empty key cannot establish a duplicate.
        if key:
            if key in seen:
                continue
            seen.add(key)
        out.append(n)
    return out
