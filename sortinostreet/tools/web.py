"""Web-search and page-fetch tools for network-enabled paper runs.

Both tools are hidden in backtests and also enforce the mode in their handlers.
web_fetch upgrades HTTP URLs to HTTPS and extracts readable text with
BeautifulSoup. web_search uses ctx.search_provider and is disabled without a
configured backend. Container network isolation separately controls sandbox
egress."""
from __future__ import annotations

import re

from sortinostreet.__about__ import DISPLAY_NAME
from sortinostreet.tools.context import BenchContext

_UA = f"Mozilla/5.0 (compatible; {DISPLAY_NAME}Bot/1.0; +paper-trading-benchmark)"
_MAX_CHARS = 12000


def web_search(ctx: BenchContext, query: str,
               allowed_domains: list | None = None,
               blocked_domains: list | None = None) -> dict:
    if ctx.mode == "backtest":
        return {"error": "web_search is not available in this session."}
    if ctx.search_provider is None:
        return {"query": query, "results": [], "note": "no web_search backend configured"}
    try:
        results = ctx.search_provider.search(
            query, allowed_domains=allowed_domains, blocked_domains=blocked_domains)
    except Exception as e:
        return {"query": query, "error": f"search failed: {type(e).__name__}: {e}"}
    return {"query": query, "count": len(results), "results": results}


def web_fetch(ctx: BenchContext, url: str, prompt: str | None = None) -> dict:
    if ctx.mode == "backtest":
        return {"error": "web_fetch is not available in this session."}
    import requests

    url = _https(url)
    try:
        resp = requests.get(url, headers={"User-Agent": _UA}, timeout=20)
        resp.raise_for_status()
    except Exception as e:
        return {"error": f"fetch failed: {type(e).__name__}: {e}", "url": url}

    ctype = resp.headers.get("content-type", "")
    if "html" not in ctype and "text" not in ctype and "json" not in ctype:
        return {"url": str(resp.url), "content_type": ctype,
                "note": "non-text content not fetched"}

    text = _to_text(resp.text) if "html" in ctype else resp.text
    truncated = len(text) > _MAX_CHARS
    return {"url": str(resp.url), "prompt": prompt,
            "content": text[:_MAX_CHARS] + ("\n…(truncated)" if truncated else ""),
            "truncated": truncated}


def _https(url: str) -> str:
    if url.startswith("http://"):
        return "https://" + url[len("http://"):]
    if not url.startswith("https://"):
        return "https://" + url
    return url


def _to_text(html: str) -> str:
    """HTML -> readable text/markdown-ish (drop boilerplate, keep title + body)."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav",
                     "aside", "form", "svg", "iframe"]):
        tag.decompose()
    title = soup.title.string.strip() if soup.title and soup.title.string else ""
    main = soup.find("main") or soup.find("article") or soup.body or soup
    text = main.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return (f"# {title}\n\n" if title else "") + text
