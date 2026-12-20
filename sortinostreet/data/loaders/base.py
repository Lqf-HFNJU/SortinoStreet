"""Loader base — a duck-typed data source wrapped behind a uniform fetch API.

Each loader wraps ONE upstream API (Alpaca, yfinance, Polygon, ...). It self-
declares (a) `markets` it can serve and (b) which data types it supports (by
overriding the matching `fetch_*`). `LiveMarketData` (data/providers/live.py) walks a
per-data-type chain of loader names and calls the first available+supporting one,
falling back on error — so a single source being down or unsubscribed degrades
gracefully instead of failing the window.

Minute bars use a half-open time range. Other observations use an `as_of`
cutoff. Loaders register with `@LOADER_REGISTRY.register("name")`.
"""
from __future__ import annotations

from datetime import datetime

from sortinostreet.core.models import Bar, Fundamentals, NewsItem, Quote

# data-type keys used by DataRouting / LiveMarketData
DATA_TYPES = ("bars", "quote", "fundamentals", "news", "macro_news")

# When `since` is None, news endpoints that REQUIRE a from-date fetch this many
# days back from as_of — enough to fill the top-N most recent (we only return N).
DEFAULT_NEWS_WINDOW_DAYS = 30


class Loader:
    """Override only the `fetch_*` your source supports; leave the rest. Declare
    `name` and `markets` as class attrs. `is_available()` gates on creds/imports."""

    name: str = ""
    markets: set[str] = set()

    def is_available(self) -> bool:
        """Cheap precondition check (creds present, optional lib importable)."""
        return True

    # ── fetch surface (override what you support) ────────────────────────────
    def fetch_bars(self, symbol: str, *, start: datetime, end: datetime) -> list[Bar]:
        """Unadjusted, start-labelled one-minute bars in [start, end).

        The provider owns session filtering, aggregation and lookback.
        """
        raise NotImplementedError

    def fetch_current_minute(self, symbol: str, *, as_of: datetime) -> Bar | None:
        """Observed trades in the active minute. A historical OHLC row cannot establish this."""
        return None

    def fetch_quote(self, symbol: str, *, as_of: datetime) -> Quote:
        raise NotImplementedError

    def fetch_quotes(self, symbols: list[str], *, as_of: datetime) -> dict[str, Quote]:
        """Batch snapshot. Default loops fetch_quote (best-effort per symbol); sources that
        have a native batch endpoint (Alpaca snapshot) override this for one round-trip."""
        out: dict[str, Quote] = {}
        for s in symbols:
            try:
                out[s] = self.fetch_quote(s, as_of=as_of)
            except Exception:
                continue
        return out

    def fetch_fundamentals(self, symbol: str, *, as_of: datetime) -> Fundamentals:
        raise NotImplementedError

    def fetch_news(
        self, symbol: str, *, as_of: datetime, since: datetime | None = None
    ) -> list[NewsItem]:
        """Per-symbol news in (since, as_of]. `since=None` -> a recent default window
        (DEFAULT_NEWS_WINDOW_DAYS) since we only ever return the top-N most recent."""
        raise NotImplementedError

    def fetch_macro_news(
        self, *, as_of: datetime, since: datetime | None = None
    ) -> list[NewsItem]:
        """Market-wide / macro news (Fed, rates, oil, geopolitics) — NOT symbol-tied.
        Same time semantics as fetch_news."""
        raise NotImplementedError

    # ── fundamentals SECTIONS (each returns a plain dict; override what you source).
    #    `financials` is served by fetch_fundamentals above (typed Fundamentals). ──
    def fetch_profile(self, symbol: str, *, as_of: datetime) -> dict:
        """Company profile: name/exchange/country/IPO/market cap/sector/industry/summary."""
        raise NotImplementedError

    def fetch_valuation(self, symbol: str, *, as_of: datetime) -> dict:
        """Valuation + key ratios (PE/PB/PS/PEG/ROE/ROA/margins/52w/beta/yield/…)."""
        raise NotImplementedError

    def fetch_analyst(self, symbol: str, *, as_of: datetime) -> dict:
        """Analyst rating consensus (strongBuy/buy/hold/sell counts)."""
        raise NotImplementedError

    def fetch_analyst_changes(self, symbol: str, *, as_of: datetime) -> dict:
        """Recent analyst rating changes (upgrades/downgrades + price-target moves)."""
        raise NotImplementedError

    def fetch_research(self, symbol: str, *, as_of: datetime) -> dict:
        """Broker research reports (Morningstar/Argus): provider/title/rating/target."""
        raise NotImplementedError

    def fetch_ownership(self, symbol: str, *, as_of: datetime) -> dict:
        """Shareholders: insider/institution % summary."""
        raise NotImplementedError

    def fetch_institutional_holders(self, symbol: str, *, as_of: datetime) -> dict:
        """Top institutional holders list (Vanguard/Blackrock-style) with % held / % change."""
        raise NotImplementedError

    def fetch_insider(self, symbol: str, *, as_of: datetime) -> dict:
        """Insider activity: monthly sentiment (mspr) + recent insider transactions."""
        raise NotImplementedError

    def fetch_earnings(self, symbol: str, *, as_of: datetime) -> dict:
        """EPS surprise history + next-period estimate."""
        raise NotImplementedError

    def fetch_estimates(self, symbol: str, *, as_of: datetime) -> dict:
        """Forward analyst estimates (consensus): EPS & revenue for current/next quarter &
        year (avg/low/high/#analysts/growth), estimate-revision trend, growth forecasts."""
        raise NotImplementedError

    def fetch_quarter_estimates(self, symbol: str, *, as_of: datetime) -> dict:
        """Per-quarter consensus map {date: {eps_estimate, revenue_estimate}} INCLUDING the
        just-reported quarter — used for financials.vs_estimate's revenue beat/miss. Only
        Alpha Vantage (EARNINGS_ESTIMATES) provides this among free sources."""
        raise NotImplementedError

    def fetch_calendar(self, symbol: str, *, as_of: datetime) -> dict:
        """Key dates: next earnings, ex-dividend/dividend, splits (lockup unavailable free)."""
        raise NotImplementedError

    def fetch_corporate_actions(self, symbol: str, *, as_of: datetime) -> dict:
        """Dividends + splits fallback (used when the primary calendar source is unavailable)."""
        raise NotImplementedError

    def fetch_alt_data(self, symbol: str, *, as_of: datetime) -> dict:
        """Alternative data (Finnhub-only): gov contracts / lobbying / H1B visas / patents (aggregated)."""
        raise NotImplementedError

    # ── capability introspection (did the subclass override fetch_<type>?) ───
    def supports(self, data_type: str) -> bool:
        meth = f"fetch_{data_type}"
        return getattr(type(self), meth, None) is not getattr(Loader, meth, None)
