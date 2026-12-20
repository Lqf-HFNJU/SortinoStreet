"""Filter the merged market-wide news feed before applying the live result limit.

The default rules run locally. Setting `macro_filter.method` to `llm` selects
the configured classifier when the model, endpoint and key are available.
Missing configuration or repeated request failures trigger the rule fallback.
"""
from __future__ import annotations

import os
from typing import Protocol

from sortinostreet.core.models import NewsItem
from sortinostreet.data.macro_news_filter.rules_filter import RuleMacroFilter, is_macro_news

__all__ = ["MacroNewsFilter", "RuleMacroFilter", "is_macro_news", "build_macro_filter"]


class MacroNewsFilter(Protocol):
    def keep(self, items: list[NewsItem]) -> list[NewsItem]:
        """Return the subset of `items` that read as genuinely macroeconomic."""
        ...


def build_macro_filter(cfg) -> MacroNewsFilter:
    """Construct the filter from `config.macro_filter`. Falls back to the rule filter
    when method='llm' but the dedicated endpoint/key aren't configured."""
    method = getattr(cfg, "method", "rules")
    if method == "llm":
        endpoint = os.environ.get("MACRO_FILTER_ENDPOINT", "")
        api_key = os.environ.get("MACRO_FILTER_API_KEY", "")
        model = getattr(cfg, "model", "") or ""
        if endpoint and api_key and model:
            from sortinostreet.data.macro_news_filter.llm_filter import LLMMacroFilter
            return LLMMacroFilter(endpoint, api_key, model)
    return RuleMacroFilter()
