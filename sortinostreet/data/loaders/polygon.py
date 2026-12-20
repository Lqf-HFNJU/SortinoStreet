"""US financial statements and news from Polygon (Massive).

The filing cutoff uses the calendar date of `as_of`. News uses the full
publication timestamp.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sortinostreet.core.models import Fundamentals, NewsItem
from sortinostreet.core.registry import LOADER_REGISTRY
from sortinostreet.data.loaders.base import DEFAULT_NEWS_WINDOW_DAYS, Loader

# curated standardized fields -> (statement, polygon field key)
_FIELDS = {
    "revenue": ("income_statement", "revenues"),
    "gross_profit": ("income_statement", "gross_profit"),
    "operating_income": ("income_statement", "operating_income_loss"),
    "net_income": ("income_statement", "net_income_loss"),
    "eps_basic": ("income_statement", "basic_earnings_per_share"),
    "eps_diluted": ("income_statement", "diluted_earnings_per_share"),
    "assets": ("balance_sheet", "assets"),
    "liabilities": ("balance_sheet", "liabilities"),
    "equity": ("balance_sheet", "equity"),
    "operating_cash_flow": ("cash_flow_statement", "net_cash_flow_from_operating_activities"),
}


def _date(s, default: datetime) -> datetime:
    if not s:
        return default
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00").split("T")[0])
    except ValueError:
        return default


@LOADER_REGISTRY.register("polygon")
class PolygonLoader(Loader):
    name = "polygon"
    markets = {"us_equity"}

    def __init__(self) -> None:
        import os
        self._key = os.environ.get("POLYGON_API_KEY", "")

    def is_available(self) -> bool:
        return bool(self._key)

    def fetch_fundamentals(self, symbol: str, *, as_of: datetime) -> Fundamentals:
        import requests
        as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        params = {
            "ticker": symbol,
            "filing_date.lte": as_of.date().isoformat(),
            "order": "desc", "sort": "filing_date", "limit": 4,
            "apiKey": self._key,
        }
        r = requests.get("https://api.polygon.io/vX/reference/financials", params=params, timeout=20)
        r.raise_for_status()
        results = r.json().get("results", [])
        # take the most recent filing that actually carries real dates (skip TTM rows whose
        # filing_date/end_date are null — never fabricate as_of for those)
        res = next((x for x in results if x.get("filing_date") and x.get("end_date")), None)
        if res is None:
            raise RuntimeError(f"polygon: no dated financials for {symbol} filed before {as_of.date()}")
        fin = res.get("financials", {})
        line_items: dict[str, float] = {}
        for key, (stmt, field) in _FIELDS.items():
            cell = fin.get(stmt, {}).get(field, {})
            val = cell.get("value") if isinstance(cell, dict) else None
            if isinstance(val, (int, float)):
                line_items[key] = float(val)
        return Fundamentals(
            symbol=symbol,
            period_end=_date(res.get("end_date"), as_of),
            filing_date=_date(res.get("filing_date"), as_of),
            fiscal_period=str(res.get("fiscal_period", "")),
            line_items=line_items,
            as_of=as_of,
        )

    def fetch_calendar(self, symbol: str, *, as_of: datetime) -> dict:
        """Dividends (declaration/ex/record/pay — incl. already-announced future) + splits."""
        import requests

        def get(path):
            r = requests.get(f"https://api.polygon.io{path}",
                             params={"ticker": symbol, "limit": 4, "apiKey": self._key}, timeout=20)
            r.raise_for_status()
            return r.json().get("results", []) or []

        divs = get("/v3/reference/dividends")
        splits = get("/v3/reference/splits")
        return {
            "dividends": [
                {"ex_date": x.get("ex_dividend_date"), "pay_date": x.get("pay_date"),
                 "record_date": x.get("record_date"), "declaration_date": x.get("declaration_date"),
                 "amount": x.get("cash_amount"), "frequency": x.get("frequency")}
                for x in divs],
            "splits": [
                {"execution_date": x.get("execution_date"), "from": x.get("split_from"), "to": x.get("split_to")}
                for x in splits],
        }

    # ── news (PIT: only articles published <= as_of) ─────────────────────────────
    def fetch_news(self, symbol: str, *, as_of: datetime, since: datetime | None = None) -> list[NewsItem]:
        """Per-symbol news via /v2/reference/news?ticker=. PIT-filtered by published_utc."""
        return self._news(symbol, as_of=as_of, since=since)

    def fetch_macro_news(self, *, as_of: datetime, since: datetime | None = None) -> list[NewsItem]:
        """Market-wide news — the same endpoint with NO ticker filter."""
        return self._news(None, as_of=as_of, since=since)

    def _news(self, symbol: str | None, *, as_of: datetime, since: datetime | None) -> list[NewsItem]:
        import requests
        as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        frm = since or (as_of - timedelta(days=DEFAULT_NEWS_WINDOW_DAYS))
        params = {
            "published_utc.gte": frm.date().isoformat(),
            "published_utc.lte": as_of.isoformat(),     # PIT upper bound (full instant)
            "order": "desc", "sort": "published_utc", "limit": 50, "apiKey": self._key,
        }
        if symbol:
            params["ticker"] = symbol
        r = requests.get("https://api.polygon.io/v2/reference/news", params=params, timeout=20)
        r.raise_for_status()
        out: list[NewsItem] = []
        for n in r.json().get("results", []):
            pub = n.get("published_utc")
            try:
                ts = datetime.fromisoformat(pub.replace("Z", "+00:00")) if pub else as_of
            except (ValueError, AttributeError):
                ts = as_of
            if ts > as_of or ts < frm:                  # PIT bounds (server date-only gte can slip)
                continue
            out.append(NewsItem(
                headline=n.get("title", ""), summary=n.get("description", ""),
                source=(n.get("publisher") or {}).get("name", "polygon"),
                published_at=ts, url=n.get("article_url") or None,
                symbols=tuple(n.get("tickers", []) or ([symbol] if symbol else []))))
        out.sort(key=lambda x: x.published_at, reverse=True)
        return out
