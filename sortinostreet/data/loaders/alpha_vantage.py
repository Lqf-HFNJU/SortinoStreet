"""Alpha Vantage estimates, macro series and news with sentiment scores.

When configured as a news source, Alpha Vantage uses a separate cache in
LiveNewsFeed to limit requests and retain the last nonempty response.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from sortinostreet.core.models import NewsItem
from sortinostreet.core.registry import LOADER_REGISTRY
from sortinostreet.data.loaders.base import DEFAULT_NEWS_WINDOW_DAYS, Loader

# Space out requests for successive macro series. A per-second throttle
# allows one retry after a separate delay. Both intervals are in seconds.
_AV_PACE = 1.1
_AV_RETRY_WAIT = 1.3


def _fnum(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


@LOADER_REGISTRY.register("alpha_vantage")
class AlphaVantageLoader(Loader):
    name = "alpha_vantage"
    markets = {"us_equity"}

    def __init__(self) -> None:
        import os
        self._key = os.environ.get("ALPHA_VANTAGE_API_KEY", "")

    def is_available(self) -> bool:
        return bool(self._key)

    def _earnings_estimates(self, symbol: str) -> list:
        import requests
        r = requests.get("https://www.alphavantage.co/query",
                         params={"function": "EARNINGS_ESTIMATES", "symbol": symbol, "apikey": self._key},
                         timeout=25)
        r.raise_for_status()
        return (r.json() or {}).get("estimates", [])         # absent when quota exhausted -> []

    def fetch_quarter_estimates(self, symbol: str, *, as_of: datetime) -> dict:
        """Per-quarter consensus {date: {eps_estimate, revenue_estimate}} incl. reported quarter."""
        quarters: dict = {}
        for e in self._earnings_estimates(symbol):
            d = e.get("date")
            if e.get("horizon") == "fiscal quarter" and d:
                quarters[d] = {"eps_estimate": _fnum(e.get("eps_estimate_average")),
                               "revenue_estimate": _fnum(e.get("revenue_estimate_average"))}
        return quarters

    def fetch_estimates(self, symbol: str, *, as_of: datetime) -> dict:
        """Return forward EPS and revenue consensus for upcoming reporting periods."""
        as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        cutoff = as_of.date().isoformat()
        fwd_eps, fwd_rev = [], []
        for e in self._earnings_estimates(symbol):
            d = e.get("date")
            if not d or d <= cutoff:                          # forward only
                continue
            fwd_eps.append({"period": d, "horizon": e.get("horizon"), "avg": _fnum(e.get("eps_estimate_average")),
                            "low": _fnum(e.get("eps_estimate_low")), "high": _fnum(e.get("eps_estimate_high")),
                            "analysts": _fnum(e.get("eps_estimate_analyst_count"))})
            fwd_rev.append({"period": d, "horizon": e.get("horizon"), "avg": _fnum(e.get("revenue_estimate_average")),
                            "low": _fnum(e.get("revenue_estimate_low")), "high": _fnum(e.get("revenue_estimate_high")),
                            "analysts": _fnum(e.get("revenue_estimate_analyst_count"))})
        fwd_eps.sort(key=lambda x: x["period"])
        fwd_rev.sort(key=lambda x: x["period"])
        out: dict = {}
        if fwd_eps:
            out["eps"] = fwd_eps[:4]
        if fwd_rev:
            out["revenue"] = fwd_rev[:4]
        return out

    # Treasury yields and commodity prices
    def _av(self, function: str, **params):
        """Fetch a macro series, retrying a per-second throttle once.

        Alpha Vantage can signal limits in an HTTP 200 response through
        `Information` or `Note`. A daily quota error returns None immediately.
        """
        import requests
        for attempt in range(2):
            r = requests.get("https://www.alphavantage.co/query",
                             params={"function": function, "apikey": self._key, **params},
                             timeout=25)
            try:
                r.raise_for_status()
            except Exception:
                return None
            body = r.json() or {}
            if "data" in body:
                return body
            msg = str(body.get("Information") or body.get("Note") or "").lower()
            # per-second throttle is the only retryable signal; per-day quota is not.
            if attempt == 0 and "per second" in msg:
                time.sleep(_AV_RETRY_WAIT)
                continue
            return None             # quota hit / not yet released — caller serves cache
        return None

    @staticmethod
    def _latest(blob, n: int = 1):
        """Most-recent N rows from an AV macro series (the response is reverse-chronological)."""
        rows = (blob or {}).get("data") or []
        out = []
        for x in rows[:n]:
            v = _fnum(x.get("value"))
            if v is None:
                continue
            out.append({"date": x.get("date"), "value": v})
        return out

    # Yield and commodity series use Alpha Vantage. Equity proxies use Alpaca's
    # SPY/QQQ/DIA snapshots through LiveMacro._equity_indices.
    _YIELD_MATURITIES = ["3month", "2year", "5year", "10year", "30year"]
    _COMMODITIES = [
        ("wti", "WTI", "daily", "USD/bbl"),
        ("brent", "BRENT", "daily", "USD/bbl"),
        ("natgas", "NATURAL_GAS", "daily", "USD/MMBtu"),
    ]

    def fetch_yield_curve(self) -> dict | None:
        """Return Treasury yields in percent, daily changes and spreads in basis points.

        List missing maturities in partial results. Return None if all are missing.
        """
        rates: dict = {}
        changes: dict = {}
        as_of = None
        missing: list[str] = []
        for i, m in enumerate(self._YIELD_MATURITIES):
            if i:
                time.sleep(_AV_PACE)
            blob = self._av("TREASURY_YIELD", interval="daily", maturity=m)
            rows = self._latest(blob, 2)    # 2 rows = latest + prior, for the daily change
            if not rows:
                missing.append(m)
                continue
            rates[m] = rows[0]["value"]
            as_of = rows[0]["date"]         # all maturities share the latest business day
            if len(rows) > 1 and rows[1]["value"] is not None:
                changes[m] = round((rows[0]["value"] - rows[1]["value"]) * 100, 1)
        if not rates:
            return None                     # all-empty -> routed marks 'unavailable'
        out: dict = {"as_of": as_of, "rates_pct": rates, "change_bps": changes}
        # convenient spreads (the canonical recession-watch ones)
        if rates.get("10year") is not None and rates.get("2year") is not None:
            out["spread_10y_2y_bps"] = round((rates["10year"] - rates["2year"]) * 100, 1)
        if rates.get("10year") is not None and rates.get("3month") is not None:
            out["spread_10y_3m_bps"] = round((rates["10year"] - rates["3month"]) * 100, 1)
        if missing:                         # don't silently hand back a partial curve
            out["partial"] = True
            out["missing"] = missing
        return out

    def fetch_commodities(self) -> dict | None:
        """Crude (WTI/Brent) + nat-gas latest prints. Daily — for higher-frequency use the
        Alpaca proxies via get_macro view=market_proxies. None when all are unavailable."""
        out: dict = {}
        for i, (key, fn, interval, unit) in enumerate(self._COMMODITIES):
            if i:
                time.sleep(_AV_PACE)
            blob = self._av(fn, interval=interval)
            row = self._latest(blob, 1)
            if row:
                out[key] = {"value": row[0]["value"], "as_of": row[0]["date"], "unit": unit}
        return out or None

    def fetch_news(self, symbol: str, *, as_of: datetime, since: datetime | None = None) -> list[NewsItem]:
        as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        frm = since or (as_of - timedelta(days=DEFAULT_NEWS_WINDOW_DAYS))
        return self._query({"tickers": symbol}, as_of, frm, symbol=symbol)

    def fetch_macro_news(self, *, as_of: datetime, since: datetime | None = None) -> list[NewsItem]:
        """Macro via NEWS_SENTIMENT topic filter (economy + monetary policy)."""
        as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        frm = since or (as_of - timedelta(days=DEFAULT_NEWS_WINDOW_DAYS))
        return self._query({"topics": "economy_macro,economy_monetary"}, as_of, frm, symbol=None)

    def _query(self, extra: dict, as_of: datetime, frm: datetime, *, symbol: str | None) -> list[NewsItem]:
        import requests
        params = {
            "function": "NEWS_SENTIMENT",
            "time_from": frm.strftime("%Y%m%dT%H%M"),
            "limit": 50, "sort": "LATEST", "apikey": self._key, **extra,
        }
        r = requests.get("https://www.alphavantage.co/query", params=params, timeout=25)
        r.raise_for_status()
        feed = (r.json() or {}).get("feed", [])      # missing when quota exhausted -> []
        out: list[NewsItem] = []
        for item in feed:
            try:
                pub = datetime.strptime(item.get("time_published", ""), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
            except ValueError:
                pub = as_of
            if pub > as_of or pub < frm:
                continue
            out.append(NewsItem(
                headline=item.get("title", ""), summary=item.get("summary", ""),
                source=item.get("source", "alpha_vantage"), published_at=pub,
                url=item.get("url") or None,
                symbols=(symbol,) if symbol else (),
                sentiment=self._sentiment(item, symbol)))
        out.sort(key=lambda n: n.published_at, reverse=True)
        return out

    @staticmethod
    def _sentiment(item: dict, symbol: str | None) -> float | None:
        if symbol:
            for ts in item.get("ticker_sentiment", []):
                if ts.get("ticker") == symbol:
                    try:
                        return float(ts.get("ticker_sentiment_score"))
                    except (TypeError, ValueError):
                        break
        try:
            return float(item.get("overall_sentiment_score"))
        except (TypeError, ValueError):
            return None
