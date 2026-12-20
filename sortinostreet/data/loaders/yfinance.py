"""Fetch bars, quotes, news and fundamentals through yfinance.

The latest company snapshot has no verified filing timestamp. Its period_end
and filing_date fields use the query time as a placeholder, so this snapshot
cannot establish what was public on a historical date.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sortinostreet.core.models import Bar, Fundamentals, NewsItem, Quote
from sortinostreet.core.registry import LOADER_REGISTRY
from sortinostreet.data.loaders.base import DEFAULT_NEWS_WINDOW_DAYS, Loader


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _clean(v):
    """Make a pandas/numpy cell JSON-safe: NaN->None, Timestamp->ISO date, numpy->python."""
    try:
        import pandas as pd
        if not isinstance(v, (list, dict, str)) and pd.isna(v):
            return None
    except Exception:
        pass
    if hasattr(v, "isoformat"):
        s = v.isoformat()
        return s[:10] if "T" in s else s
    if hasattr(v, "item"):
        try:
            return v.item()
        except Exception:
            pass
    return v


def _attr(obj, name):
    """Safe property access — yfinance properties trigger network fetches that can
    raise (cookie/crumb, 429); getattr only swallows AttributeError, so wrap broadly."""
    try:
        return getattr(obj, name)
    except Exception:
        return None


def _series_recent(series, as_of, n=4):
    """A yfinance date->value Series (dividends/splits) -> newest-first list of (date_str,
    value), keeping only entries on/before as_of. [] on None/empty/error."""
    out = []
    try:
        if series is None or not hasattr(series, "items") or len(series) == 0:
            return []
        cutoff = _as_utc(as_of).date().isoformat()
        for dt, val in series.items():
            ds = dt.isoformat()[:10] if hasattr(dt, "isoformat") else str(dt)[:10]
            if ds <= cutoff:
                out.append((ds, float(val)))
    except Exception:
        return []
    return out[-n:][::-1]


def _records(df, n=None) -> list[dict]:
    """Top-n rows of a yfinance DataFrame as cleaned dicts; the index (often a date)
    is exposed as 'index'. Returns [] for None/empty/error."""
    try:
        if df is None or not hasattr(df, "empty") or df.empty:
            return []
        d = df.head(n) if n else df
        out = []
        for idx, row in d.iterrows():
            rec = {"index": _clean(idx)}
            for c in d.columns:
                rec[str(c)] = _clean(row[c])
            out.append(rec)
        return out
    except Exception:
        return []


@LOADER_REGISTRY.register("yfinance")
class YFinanceLoader(Loader):
    name = "yfinance"
    markets = {"us_equity", "hk_equity", "a_share"}

    def is_available(self) -> bool:
        try:
            import yfinance  # noqa: F401
            return True
        except Exception:
            return False

    def _ticker(self, symbol: str):
        import yfinance as yf
        return yf.Ticker(symbol)

    def fetch_bars(self, symbol: str, *, start: datetime, end: datetime) -> list[Bar]:
        # Yahoo limits minute history. Page backwards in short ranges and
        # stop at the first unavailable block, retaining the most recent data.
        ticker = self._ticker(symbol)
        bars = []
        while end > start:
            boundary = (end - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
            since = max(start, boundary)
            df = ticker.history(start=since, end=end, interval="1m",
                                prepost=False, auto_adjust=False, back_adjust=False)
            if df.empty:
                break
            for ts, row in df.iterrows():
                t = _as_utc(ts.to_pydatetime())
                if since <= t < end:
                    bars.append(Bar(timestamp=t, open=float(row["Open"]), high=float(row["High"]),
                                    low=float(row["Low"]), close=float(row["Close"]),
                                    volume=float(row["Volume"])))
            end = since
        return bars

    def fetch_quote(self, symbol: str, *, as_of: datetime) -> Quote:
        fi = _attr(self._ticker(symbol), "fast_info") or {}

        def g(*keys):
            for k in keys:
                try:
                    v = fi.get(k) if hasattr(fi, "get") else getattr(fi, k, None)
                except Exception:
                    v = None
                if isinstance(v, (int, float)) and v:
                    return float(v)
            return None
        last = g("lastPrice", "last_price") or 0.0
        return Quote(symbol=symbol, bid=g("bid") or 0.0, ask=g("ask") or 0.0, last=last,
                     as_of=_as_utc(as_of), quote_ts=None,   # No tick timestamp in this snapshot.
                     day_open=g("open"), day_high=g("dayHigh", "day_high"),
                     day_low=g("dayLow", "day_low"), prev_close=g("previousClose", "previous_close"),
                     volume=g("lastVolume", "last_volume"))

    def fetch_fundamentals(self, symbol: str, *, as_of: datetime) -> Fundamentals:
        info = self._ticker(symbol).info or {}
        as_of = _as_utc(as_of)
        keys = {
            "market_cap": "marketCap", "pe": "trailingPE", "forward_pe": "forwardPE",
            "eps": "trailingEps", "revenue": "totalRevenue", "profit_margin": "profitMargins",
            "dividend_yield": "dividendYield", "beta": "beta", "book_value": "bookValue",
        }
        line_items = {
            k: float(info[src]) for k, src in keys.items()
            if isinstance(info.get(src), (int, float))
        }
        return Fundamentals(
            symbol=symbol,
            period_end=as_of,      # yfinance .info is "latest"; no precise period_end
            filing_date=as_of,     # ⚠️ stand-in (no true PIT filing_date) — see module docstring
            fiscal_period="TTM",
            line_items=line_items,
            as_of=as_of,
        )

    def fetch_news(
        self, symbol: str, *, as_of: datetime, since: datetime | None = None
    ) -> list[NewsItem]:
        as_of = _as_utc(as_of)
        floor = since or (as_of - timedelta(days=DEFAULT_NEWS_WINDOW_DAYS))  # Yahoo only keeps ~7d anyway
        out: list[NewsItem] = []
        try:
            raw = self._ticker(symbol).news or []
        except Exception:
            return out
        for item in raw:
            # News fields can be top-level or nested under "content".
            c = item.get("content", item) if isinstance(item, dict) else {}
            headline = c.get("title") or item.get("title") or ""
            if not headline:
                continue
            pub = c.get("pubDate") or item.get("providerPublishTime")
            published_at = self._parse_time(pub)
            if published_at is None:
                published_at = as_of
            if published_at > as_of or published_at < floor:
                continue
            provider = ""
            prov = c.get("provider") or {}
            if isinstance(prov, dict):
                provider = prov.get("displayName", "")
            provider = provider or item.get("publisher", "") or "yfinance"
            url = ""
            cu = c.get("canonicalUrl") or {}
            if isinstance(cu, dict):
                url = cu.get("url", "")
            url = url or item.get("link", "")
            out.append(NewsItem(
                headline=headline, summary=c.get("summary", ""), source=provider,
                published_at=published_at, url=url or None, symbols=(symbol,),
            ))
        return out

    @staticmethod
    def _parse_time(value) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, (int, float)):       # epoch seconds
            return datetime.fromtimestamp(value, tz=timezone.utc)
        if isinstance(value, str):                # ISO 8601
            try:
                return _as_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
            except ValueError:
                return None
        return None

    # ── fundamentals sections ───────────────────────────────────────────────────
    def fetch_profile(self, symbol: str, *, as_of: datetime) -> dict:
        info = _attr(self._ticker(symbol), "info") or {}
        if not info:
            return {}
        summ = info.get("longBusinessSummary") or ""
        return {
            "name": info.get("longName") or info.get("shortName"),
            "sector": info.get("sector"), "industry": info.get("industry"),
            "exchange": info.get("exchange"), "country": info.get("country"),
            "employees": info.get("fullTimeEmployees"), "market_cap": info.get("marketCap"),
            "website": info.get("website"),
            "summary": (summ[:800] + "…") if len(summ) > 800 else summ,
        }

    def fetch_valuation(self, symbol: str, *, as_of: datetime) -> dict:
        info = _attr(self._ticker(symbol), "info") or {}
        # (info_key, clean_name, is_pct) — clean names match Finnhub's; yfinance reports
        # margins/ROE/yield as FRACTIONS, so ×100 to align with the _pct convention.
        spec = [
            ("trailingPE", "pe_ttm", False), ("forwardPE", "pe_forward", False),
            ("priceToBook", "pb", False), ("priceToSalesTrailing12Months", "ps_ttm", False),
            ("returnOnEquity", "roe_pct", True), ("returnOnAssets", "roa_pct", True),
            ("grossMargins", "gross_margin_pct", True), ("operatingMargins", "operating_margin_pct", True),
            ("profitMargins", "net_margin_pct", True), ("revenueGrowth", "revenue_growth_yoy_pct", True),
            ("currentRatio", "current_ratio", False), ("debtToEquity", "total_debt_to_equity", False),
            ("beta", "beta", False), ("dividendYield", "dividend_yield_pct", True),
            ("trailingEps", "eps_ttm", False), ("fiftyTwoWeekHigh", "price_52w_high", False),
            ("fiftyTwoWeekLow", "price_52w_low", False),
        ]
        out = {}
        for k, clean, pct in spec:
            v = info.get(k)
            if isinstance(v, (int, float)):
                out[clean] = v * 100 if pct else v
        return out

    def fetch_analyst(self, symbol: str, *, as_of: datetime) -> dict:
        # lean: rating consensus only (does NOT fetch upgrades_downgrades — that's analyst_changes)
        rec = _records(_attr(self._ticker(symbol), "recommendations"), 1)
        return {"consensus": {k: rec[0].get(k) for k in ("strongBuy", "buy", "hold", "sell", "strongSell")}} if rec else {}

    def fetch_analyst_changes(self, symbol: str, *, as_of: datetime) -> dict:
        cutoff = _as_utc(as_of).date().isoformat()
        changes = [r for r in _records(_attr(self._ticker(symbol), "upgrades_downgrades"))
                   if not r.get("index") or str(r["index"]) <= cutoff]
        changes.sort(key=lambda r: str(r.get("index") or ""), reverse=True)
        if not changes:
            return {}
        return {"recent_changes": [
            {"date": r.get("index"), "firm": r.get("Firm"), "from": r.get("FromGrade"),
             "to": r.get("ToGrade"), "action": r.get("Action"), "price_target": r.get("currentPriceTarget")}
            for r in changes[:8]]}

    def fetch_research(self, symbol: str, *, as_of: datetime) -> dict:
        import yfinance as yf
        info = _attr(self._ticker(symbol), "info") or {}
        key = info.get("sectorKey") or (info.get("sector") or "").lower().replace(" ", "-")
        if not key:
            return {}
        try:
            reports = getattr(yf.Sector(key), "research_reports", None) or []
        except Exception:
            return {}
        if not reports:
            return {}
        return {"reports": [{"provider": r.get("provider"), "title": r.get("headHtml") or r.get("reportTitle"),
                             "rating": r.get("investmentRating"), "target": r.get("targetPrice")}
                            for r in reports[:5]],
                "note": "sector-level (Morningstar/Argus); may not be ticker-specific"}

    def fetch_ownership(self, symbol: str, *, as_of: datetime) -> dict:
        # lean: insider/institution % summary only (does NOT fetch the holder list)
        mh = {r.get("index"): r.get("Value") for r in _records(_attr(self._ticker(symbol), "major_holders"))}
        pct_map = {"insidersPercentHeld": "insiders_pct", "institutionsPercentHeld": "institutions_pct",
                   "institutionsFloatPercentHeld": "institutions_float_pct"}
        summary: dict = {}
        for src, clean in pct_map.items():
            v = mh.get(src)
            if isinstance(v, (int, float)):
                summary[clean] = v * 100
        if isinstance(mh.get("institutionsCount"), (int, float)):
            summary["institutions_count"] = int(mh["institutionsCount"])
        return {"summary": summary} if summary else {}

    def fetch_institutional_holders(self, symbol: str, *, as_of: datetime) -> dict:
        insts = []
        for r in _records(_attr(self._ticker(symbol), "institutional_holders"), 10):
            ph, pc = r.get("pctHeld"), r.get("pctChange")
            insts.append({"holder": r.get("Holder"),
                          "pct_held": ph * 100 if isinstance(ph, (int, float)) else None,
                          "shares": r.get("Shares"), "value": r.get("Value"),
                          "pct_change": pc * 100 if isinstance(pc, (int, float)) else None})
        return {"top_institutions": insts} if insts else {}

    def fetch_insider(self, symbol: str, *, as_of: datetime) -> dict:
        txns = [{"insider": r.get("Insider"), "position": r.get("Position"), "shares": r.get("Shares"),
                 "value": r.get("Value"), "date": r.get("Start Date"), "transaction": r.get("Text")}
                for r in _records(_attr(self._ticker(symbol), "insider_transactions"), 10)]
        return {"recent_transactions": txns} if txns else {}

    def fetch_earnings(self, symbol: str, *, as_of: datetime) -> dict:
        cutoff = _as_utc(as_of).date().isoformat()
        rows = _records(_attr(self._ticker(symbol), "earnings_dates"))
        past = [r for r in rows if r.get("index") and str(r["index"]) <= cutoff]
        future = sorted([r for r in rows if r.get("index") and str(r["index"]) > cutoff],
                        key=lambda r: str(r["index"]))
        if not past and not future:
            return {}
        return {
            "history": [{"period": r.get("index"), "estimate": r.get("EPS Estimate"),
                         "reported": r.get("Reported EPS"), "surprise_pct": r.get("Surprise(%)")}
                        for r in past[:8]],
            "next": ({"date": future[0].get("index"), "eps_estimate": future[0].get("EPS Estimate")}
                     if future else None),
        }

    def fetch_estimates(self, symbol: str, *, as_of: datetime) -> dict:
        """Forward analyst consensus: EPS/revenue (current/next qtr & year) + revision trend + growth."""
        t = self._ticker(symbol)
        eps = _records(_attr(t, "earnings_estimate"))
        rev = _records(_attr(t, "revenue_estimate"))
        trend = _records(_attr(t, "eps_trend"))
        growth = _records(_attr(t, "growth_estimates"))
        out: dict = {}
        if eps:
            out["eps"] = [{"period": r.get("index"), "analysts": r.get("numberOfAnalysts"),
                           "avg": r.get("avg"), "low": r.get("low"), "high": r.get("high"),
                           "year_ago": r.get("yearAgoEps"), "growth": r.get("growth")} for r in eps]
        if rev:
            out["revenue"] = [{"period": r.get("index"), "analysts": r.get("numberOfAnalysts"),
                               "avg": r.get("avg"), "low": r.get("low"), "high": r.get("high"),
                               "year_ago": r.get("yearAgoRevenue"), "growth": r.get("growth")} for r in rev]
        if trend:
            out["eps_revision_trend"] = [{"period": r.get("index"), "current": r.get("current"),
                                          "7d_ago": r.get("7daysAgo"), "30d_ago": r.get("30daysAgo"),
                                          "60d_ago": r.get("60daysAgo"), "90d_ago": r.get("90daysAgo")} for r in trend]
        if growth:
            out["growth_forecast"] = growth
        return out

    def fetch_calendar(self, symbol: str, *, as_of: datetime) -> dict:
        cal = _attr(self._ticker(symbol), "calendar") or {}
        if not cal:
            return {}

        def d(x):
            if isinstance(x, list):
                x = x[0] if x else None
            return x.isoformat()[:10] if hasattr(x, "isoformat") else x
        # only next_earnings (full eps/revenue used by financials.next_quarter; the calendar
        # VIEW projects it to date-only). Dividend/split dates come from Polygon (richer 4-date set).
        # `when` (pre-market/post-market) comes from the SAME timestamp as the date — yfinance stamps
        # 16:00 for an after-close report — and it decides WHERE the gap lands: an after-close print
        # moves the NEXT session's open. Truncating to a date threw that away, and the backtest
        # calendar reports it, so without this the two modes answered different shapes.
        raw = cal.get("Earnings Date")
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        when = ""
        if hasattr(raw, "hour"):
            mins = raw.hour * 60 + raw.minute
            when = ("pre-market" if mins < 9 * 60 + 30
                    else "post-market" if mins >= 16 * 60 else "intraday")
        return {
            "next_earnings": {"date": d(cal.get("Earnings Date")), "when": when,
                              "eps_avg": cal.get("Earnings Average"),
                              "eps_high": cal.get("Earnings High"), "eps_low": cal.get("Earnings Low"),
                              "revenue_avg": cal.get("Revenue Average")},
        }

    def fetch_corporate_actions(self, symbol: str, *, as_of: datetime) -> dict:
        """Return recent ex-dates with dividend amounts and split ratios."""
        t = self._ticker(symbol)
        out: dict = {}
        divs = _series_recent(_attr(t, "dividends"), as_of)
        if divs:
            out["dividends"] = [{"ex_date": ds, "amount": round(a, 4)} for ds, a in divs]
        spl = _series_recent(_attr(t, "splits"), as_of)
        if spl:
            out["splits"] = [{"execution_date": ds, "ratio": r} for ds, r in spl]
        return out
