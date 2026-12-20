"""Classify market-wide headlines during paper trading.

The optional classifier uses an OpenAI-compatible chat endpoint configured with
MACRO_FILTER_ENDPOINT and MACRO_FILTER_API_KEY. After repeated request failures,
the rule-based filter continues providing market-wide news.
"""
from __future__ import annotations

import json
import time

from sortinostreet.data.macro_news_filter.rules_filter import RuleMacroFilter

_SYSTEM = (
    "You are a financial news classifier for a portfolio manager. For each article "
    "(headline + summary) decide: is this MACROECONOMIC / market-wide news that a top-down "
    "investor would weigh for REGIME decisions — i.e. monetary policy (Fed, rates, FOMC, "
    "yields), inflation (CPI/PPI/PCE), growth & labor (GDP, jobs, recession), commodities "
    "as a macro signal (oil/OPEC/energy prices), geopolitics/trade (war, tariffs, sanctions), "
    "or broad-market moves (S&P/Nasdaq/Dow/VIX/bond-market direction)? "
    "It is NOT macro if it is about a SINGLE company's product/earnings/rating, a law-firm "
    "class-action solicitation, a securities offering / dilution notice, a routine dividend "
    "declaration, or an individual-stock 'should you buy' piece. When a single-company story "
    "is only macro-relevant because it names a mega-cap, still mark it non-macro unless the "
    "core subject is the macro theme itself."
)


def _parse_verdicts(txt: str) -> dict[int, bool]:
    """Parse {"verdicts":[{"i","is_macro"}...]} -> {index: is_macro}. Salvages a
    JSON object wrapped in ``` fences or prose."""
    txt = txt or "{}"
    try:
        data = json.loads(txt)
    except json.JSONDecodeError:
        t = txt.strip().strip("`")
        t = t[t.find("{"): t.rfind("}") + 1]
        data = json.loads(t) if t else {"verdicts": []}
    out: dict[int, bool] = {}
    for v in data.get("verdicts", []):
        if isinstance(v, dict) and "i" in v:
            out[int(v["i"])] = bool(v.get("is_macro"))
    return out


class LLMMacroFilter:
    _MAX_ATTEMPTS = 3         # total tries per keep() before giving up to the rule fallback
    _BACKOFF_BASE = 0.5       # seconds; delay before retry N is _BACKOFF_BASE * 2**(N-1) (0.5s, 1s)

    def __init__(self, endpoint: str, api_key: str, model: str, *, batch: int = 20,
                 timeout: int = 60) -> None:
        self._endpoint = endpoint
        self._key = api_key
        self._model = model
        self._batch = max(1, int(batch))
        self._timeout = timeout
        self._fallback = RuleMacroFilter()

    def keep(self, items):
        if not items:
            return []
        # Retry transient endpoint failures with exponential backoff (up to _MAX_ATTEMPTS).
        # If every attempt fails, fall back to the rule filter — a classifier outage must
        # never silently empty the macro feed or let everything through.
        for attempt in range(1, self._MAX_ATTEMPTS + 1):
            try:
                verdicts = self._judge(items)
                return [n for i, n in enumerate(items) if verdicts.get(i, False)]
            except Exception:
                if attempt == self._MAX_ATTEMPTS:
                    return self._fallback.keep(items)
                time.sleep(self._BACKOFF_BASE * 2 ** (attempt - 1))

    def _judge(self, items) -> dict[int, bool]:
        """Classify the full merged list in one request before the live feed caps results."""
        import requests
        lines = [f"[{i}] {n.headline} — {(n.summary or '')[:200]}" for i, n in enumerate(items)]
        user = ('Classify each article. Return ONLY JSON {"verdicts":[{"i","is_macro"}]} '
                "with one entry per index.\n\n" + "\n".join(lines))
        r = requests.post(
            self._endpoint,
            headers={"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"},
            json={"model": self._model, "stream": False, "temperature": 0, "max_tokens": 4000,
                  "messages": [{"role": "system", "content": _SYSTEM},
                               {"role": "user", "content": user}]},
            timeout=self._timeout,
        )
        r.raise_for_status()
        return _parse_verdicts(r.json()["choices"][0]["message"]["content"])
