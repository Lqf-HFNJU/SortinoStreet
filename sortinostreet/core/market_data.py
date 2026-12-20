"""Market-data interface with an as_of boundary on every read.

Returned data must be available at or before as_of. Backtests filter bars by
simulated time and financial records by filing date; paper runs use wall time.
LiveMarketData routes data types through market-specific loader chains with
fallback. Loader market declarations are validated during configuration."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from sortinostreet.core.models import Bars, NewsItem, Quote


class MarketData(ABC):
    @abstractmethod
    def get_bars(
        self, symbol: str, timeframe: str, lookback: int, *, as_of: datetime
    ) -> Bars:
        """OHLCV bars ending at/before as_of. `lookback` = number of bars."""

    @abstractmethod
    def get_quote(self, symbol: str, *, as_of: datetime) -> Quote:
        """Latest quote/snapshot at/before as_of."""

    @abstractmethod
    def get_quotes(self, symbols: list[str], *, as_of: datetime) -> dict[str, Quote]:
        """Batch snapshot for several symbols at/before as_of (keyed by symbol; a symbol
        is omitted if no source could serve it)."""

    @abstractmethod
    def get_news(
        self, symbol: str, *, as_of: datetime, since: datetime | None = None, limit: int = 5
    ) -> list[NewsItem]:
        """Per-symbol news in (since, as_of], newest first, top `limit`. `since=None`
        -> most recent. Never future news."""

    @abstractmethod
    def get_macro_news(
        self, *, as_of: datetime, since: datetime | None = None, limit: int = 5
    ) -> list[NewsItem]:
        """Market-wide / macro news (not symbol-tied), newest first, top `limit`."""

    @abstractmethod
    def get_fundamentals(self, symbol: str, *, as_of: datetime, view=None) -> dict:
        """Comprehensive fundamentals as a dict keyed by section (profile / valuation /
        financials / analyst / research / ownership / insider / earnings / calendar /
        alt_data). `view` selects sections (list); None = all. Each section is best-effort
        from its source chain. financials is PIT-correct (filing_date <= as_of); other
        sections are current-snapshot (paper-correct)."""

    def corporate_actions(self, symbol: str, *, as_of: datetime) -> dict:
        """Return announced dividends and splits for any tradable symbol.

        This interface is independent of company fundamentals because ETFs also have
        corporate actions. Schedules must be public by as_of; an upcoming amount
        separately requires evidence that the amount was published. A schedule can
        therefore contain cash_amount=None. The default returns no events."""
        return {}

    @abstractmethod
    def get_macro(self, *, as_of: datetime, view=None) -> dict:
        """Macroeconomic snapshot as a dict keyed by view (equity_indices,
        market_proxies, yield_curve, and commodities). Values identify their source
        and distinguish ETF proxy prices from index levels.
        `view` selects which views (list); None = the default lean set. Best-effort per
        view; quota-bound sources fall back to cache."""


class NoDataSourceError(RuntimeError):
    """Raised when no loader in a data-type's chain is available for the market."""
