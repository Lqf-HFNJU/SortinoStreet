"""Web-search backends — pluggable via SEARCH_REGISTRY, default DuckDuckGo.

`web_search` (tools/web.py) delegates to a SearchProvider chosen by config name
(`search_backend`, default "duckduckgo" — keyless). A keyed backend is a @register
class plus a config change; the tool itself does not change.

A provider returns a list of {title, url, snippet}.
"""
from __future__ import annotations

from sortinostreet.core.registry import SEARCH_REGISTRY


class SearchProvider:
    def search(self, query: str, *, max_results: int = 5,
               allowed_domains: list | None = None,
               blocked_domains: list | None = None) -> list[dict]:
        raise NotImplementedError


@SEARCH_REGISTRY.register("duckduckgo")
class DuckDuckGoSearch(SearchProvider):
    """Keyless DuckDuckGo search via the `ddgs` package. Domain filters are applied
    client-side over the returned results."""

    def search(self, query, *, max_results=5, allowed_domains=None, blocked_domains=None) -> list[dict]:
        from ddgs import DDGS
        want = max_results * 3 if (allowed_domains or blocked_domains) else max_results
        out: list[dict] = []
        for r in DDGS().text(query, max_results=want):
            url = r.get("href", "") or r.get("url", "")
            if allowed_domains and not any(d.lower() in url.lower() for d in allowed_domains):
                continue
            if blocked_domains and any(d.lower() in url.lower() for d in blocked_domains):
                continue
            out.append({"title": r.get("title", ""), "url": url, "snippet": r.get("body", "")})
            if len(out) >= max_results:
                break
        return out
