"""Finnhub news and fundamentals for US equities.

Both the company and general news feeds use an inclusive publication window
from `since` to `as_of`. Omitting `since` selects the default lookback.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone

from sortinostreet.core.models import Fundamentals, NewsItem
from sortinostreet.core.registry import LOADER_REGISTRY
from sortinostreet.data.loaders.base import DEFAULT_NEWS_WINDOW_DAYS, Loader
from sortinostreet.data.news_time import FINNHUB_BENZINGA_SECONDS, as_utc, finnhub_company_correction

# standardized field -> (statement, candidate us-gaap concepts in priority order).
# Matched EXACTLY as us-gaap_<cand> (so us-gaap_Assets, not us-gaap_AssetsCurrent).
_FH_FIN = {
    "revenue": ("ic", ["RevenueFromContractWithCustomerExcludingAssessedTax",
                        "RevenueFromContractWithCustomerIncludingAssessedTax", "Revenues", "SalesRevenueNet"]),
    "gross_profit": ("ic", ["GrossProfit"]),
    "operating_income": ("ic", ["OperatingIncomeLoss"]),
    "net_income": ("ic", ["NetIncomeLoss", "ProfitLoss"]),
    "eps_basic": ("ic", ["EarningsPerShareBasic"]),
    "eps_diluted": ("ic", ["EarningsPerShareDiluted"]),
    "assets": ("bs", ["Assets"]),
    "liabilities": ("bs", ["Liabilities"]),
    "equity": ("bs", ["StockholdersEquity",
                      "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"]),
    "operating_cash_flow": ("cf", ["NetCashProvidedByUsedInOperatingActivities",
                                   "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"]),
}


def _fh_date(s, default: datetime) -> datetime:
    if not s:
        return default
    try:
        return datetime.fromisoformat(str(s).split("T")[0].split(" ")[0])
    except ValueError:
        return default


# income-statement + cash-flow items ACCUMULATE within a fiscal year (a 10-Q reports
# year-to-date, not the single quarter); balance-sheet items are point-in-time.
_FLOW_FIELDS = {"revenue", "gross_profit", "operating_income", "net_income",
                "eps_basic", "eps_diluted", "operating_cash_flow"}


def _extract_report(rep: dict) -> dict:
    items: dict[str, float] = {}
    for field, (stmt, cands) in _FH_FIN.items():
        concepts = {c.get("concept"): c.get("value") for c in rep.get(stmt, []) or []}
        for cand in cands:
            v = concepts.get(f"us-gaap_{cand}")
            if isinstance(v, (int, float)):
                items[field] = float(v)
                break
    return items

# Finnhub reports the mapped _pct fields in percentage points.
# The profile section reports market capitalization in absolute USD.
_VAL_MAP = [
    ("peTTM", "pe_ttm"), ("peAnnual", "pe_annual"), ("pbAnnual", "pb"), ("psTTM", "ps_ttm"),
    ("pcfShareTTM", "pcf_ttm"), ("ptbvAnnual", "ptbv"),
    ("roeTTM", "roe_pct"), ("roaTTM", "roa_pct"), ("roiTTM", "roi_pct"),
    ("grossMarginTTM", "gross_margin_pct"), ("operatingMarginTTM", "operating_margin_pct"),
    ("netProfitMarginTTM", "net_margin_pct"),
    ("currentRatioAnnual", "current_ratio"), ("quickRatioAnnual", "quick_ratio"),
    ("longTermDebt/equityAnnual", "lt_debt_to_equity"), ("totalDebt/totalEquityAnnual", "total_debt_to_equity"),
    ("epsTTM", "eps_ttm"), ("epsGrowthTTMYoy", "eps_growth_yoy_pct"), ("revenueGrowthTTMYoy", "revenue_growth_yoy_pct"),
    ("revenuePerShareTTM", "revenue_per_share_ttm"), ("bookValuePerShareAnnual", "book_value_per_share"),
    ("dividendYieldIndicatedAnnual", "dividend_yield_pct"), ("dividendPerShareTTM", "dividend_per_share_ttm"),
    ("payoutRatioTTM", "payout_ratio_pct"), ("beta", "beta"),
    ("52WeekHigh", "price_52w_high"), ("52WeekLow", "price_52w_low"),
]


@LOADER_REGISTRY.register("finnhub")
class FinnhubLoader(Loader):
    name = "finnhub"
    markets = {"us_equity"}

    def __init__(self) -> None:
        import os
        self._key = os.environ.get("FINNHUB_API_KEY", "")

    def is_available(self) -> bool:
        return bool(self._key)

    def _get(self, path: str, **params):
        import requests
        params["token"] = self._key
        r = requests.get(f"https://finnhub.io/api/v1{path}", params=params, timeout=20)
        r.raise_for_status()
        return r.json()

    def fetch_fundamentals(self, symbol: str, *, as_of: datetime) -> Fundamentals:
        """Select the latest reported period by filing date cutoff.

        For cumulative flows, subtract the prior report with the same fiscal
        start date when available to obtain a single quarter.
        """
        as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        cutoff = as_of.date().isoformat()
        data = (self._get("/stock/financials-reported", symbol=symbol, freq="quarterly") or {}).get("data", []) or []
        filed = sorted((d for d in data if (d.get("filedDate") or "")[:10] <= cutoff),
                       key=lambda d: (d.get("endDate") or ""), reverse=True)
        if not filed:
            raise RuntimeError(f"finnhub: no financials filed before {cutoff} for {symbol}")
        target = filed[0]
        items = _extract_report(target.get("report", {}))
        start, end = _fh_date(target.get("startDate"), as_of), _fh_date(target.get("endDate"), as_of)
        # de-cumulate flows when the reported window spans more than ~1 quarter (Q2/Q3/FY YTD)
        if (end - start).days > 100:
            prevs = [d for d in filed if d is not target
                     and _fh_date(d.get("startDate"), as_of) == start
                     and _fh_date(d.get("endDate"), as_of) < end]
            if prevs:
                prev = _extract_report(max(prevs, key=lambda d: d.get("endDate") or "").get("report", {}))
                for fld in _FLOW_FIELDS:
                    if fld in items and fld in prev:
                        items[fld] = round(items[fld] - prev[fld], 4)
        q = target.get("quarter")
        fp = "FY" if target.get("form") == "10-K" else (f"Q{q}" if q else (target.get("form") or ""))
        return Fundamentals(symbol=symbol, period_end=end, filing_date=_fh_date(target.get("filedDate"), as_of),
                            fiscal_period=fp, line_items=items, as_of=as_of)

    def fetch_news(self, symbol: str, *, as_of: datetime, since: datetime | None = None) -> list[NewsItem]:
        as_of = as_utc(as_of)
        frm = as_utc(since) if since else as_of - timedelta(days=DEFAULT_NEWS_WINDOW_DAYS)
        # Finnhub selects UTC dates on the raw clock. Include the preceding page
        # when a corrected publication could cross UTC midnight.
        raw_start = frm - timedelta(seconds=FINNHUB_BENZINGA_SECONDS)
        params = {
            "symbol": symbol,
            "from": raw_start.date().isoformat(),
            "to": as_of.date().isoformat(),
        }
        return self._parse(self._get("/company-news", **params), as_of, frm, symbols=(symbol,))

    def fetch_macro_news(self, *, as_of: datetime, since: datetime | None = None) -> list[NewsItem]:
        """Filter Finnhub's general news stream by publication time locally."""
        as_of = as_utc(as_of)
        frm = as_utc(since) if since else as_of - timedelta(days=DEFAULT_NEWS_WINDOW_DAYS)
        return self._parse(self._get("/news", category="general"), as_of, frm, symbols=())

    @staticmethod
    def _parse(raw, as_of: datetime, frm: datetime, *, symbols: tuple[str, ...]) -> list[NewsItem]:
        out: list[NewsItem] = []
        for item in raw or []:
            if not isinstance(item, dict):
                continue
            ts = item.get("datetime")
            if type(ts) not in (int, float) or not 0 < ts <= 100_000_000_000:
                continue
            source = item.get("source") or "finnhub"
            if not isinstance(source, str):
                continue
            correction = finnhub_company_correction(source) if symbols else 0
            pub = datetime.fromtimestamp(int(ts) + correction, tz=timezone.utc)
            if pub > as_of or pub < frm:             # PIT upper bound + `since` lower bound
                continue
            out.append(NewsItem(
                headline=item.get("headline", ""), summary=item.get("summary", ""),
                source=source, published_at=pub,
                url=item.get("url") or None, symbols=symbols))
        out.sort(key=lambda n: n.published_at, reverse=True)
        return out

    # ── fundamentals sections ───────────────────────────────────────────────────
    def fetch_profile(self, symbol: str, *, as_of: datetime) -> dict:
        p = self._get("/stock/profile2", symbol=symbol) or {}
        mc = p.get("marketCapitalization")          # Finnhub reports in MILLIONS
        so = p.get("shareOutstanding")              # ditto (millions of shares)
        return {
            "name": p.get("name"), "exchange": p.get("exchange"), "country": p.get("country"),
            "currency": p.get("currency"), "ipo": p.get("ipo"),
            "market_cap": round(mc * 1e6) if isinstance(mc, (int, float)) else None,        # absolute USD
            "shares_outstanding": round(so * 1e6) if isinstance(so, (int, float)) else None,  # absolute shares
            "industry": p.get("finnhubIndustry"), "website": p.get("weburl"),
        }

    def fetch_valuation(self, symbol: str, *, as_of: datetime) -> dict:
        m = (self._get("/stock/metric", symbol=symbol, metric="all") or {}).get("metric", {})
        return {clean: m[fk] for fk, clean in _VAL_MAP if m.get(fk) is not None}

    def fetch_analyst(self, symbol: str, *, as_of: datetime) -> dict:
        recs = self._get("/stock/recommendation", symbol=symbol) or []
        latest = recs[0] if recs else {}
        return {"consensus": {k: latest.get(k) for k in ("strongBuy", "buy", "hold", "sell", "strongSell")},
                "consensus_period": latest.get("period")}

    def fetch_insider(self, symbol: str, *, as_of: datetime) -> dict:
        as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        frm = (as_of - timedelta(days=180)).date().isoformat()
        to = as_of.date().isoformat()
        sent = (self._get("/stock/insider-sentiment", symbol=symbol, **{"from": frm, "to": to}) or {}).get("data", [])
        txns = (self._get("/stock/insider-transactions", symbol=symbol, **{"from": frm, "to": to}) or {}).get("data", [])
        return {
            "sentiment_mspr": [
                {"year": d.get("year"), "month": d.get("month"),
                 "mspr": round(d["mspr"], 1) if isinstance(d.get("mspr"), (int, float)) else None,
                 "net_change": d.get("change")}
                for d in sent[-6:]],
            "recent_transactions": [
                {"name": t.get("name"), "date": t.get("transactionDate"), "code": t.get("transactionCode"),
                 "shares_change": t.get("change"), "price": t.get("transactionPrice")}
                for t in txns
                if not t.get("transactionDate") or t["transactionDate"] <= to][:10],
        }

    def fetch_earnings(self, symbol: str, *, as_of: datetime) -> dict:
        e = self._get("/stock/earnings", symbol=symbol) or []
        return {"surprise_history": [
            {"period": x.get("period"), "estimate": x.get("estimate"),
             "actual": x.get("actual"), "surprise_pct": x.get("surprisePercent")}
            for x in e[:8]]}

    def fetch_calendar(self, symbol: str, *, as_of: datetime) -> dict:
        """Return the next earnings date and any EPS and revenue estimates."""
        as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        frm = as_of.date().isoformat()
        to = (as_of + timedelta(days=180)).date().isoformat()
        data = (self._get("/calendar/earnings", symbol=symbol, **{"from": frm, "to": to}) or {}).get("earningsCalendar", [])
        future = sorted([x for x in data if x.get("date") and x["date"] >= frm], key=lambda x: x["date"])
        if not future:
            return {}
        n = future[0]
        return {"next_earnings": {"date": n.get("date"), "eps_avg": n.get("epsEstimate"),
                                  "revenue_avg": n.get("revenueEstimate")}}

    def fetch_alt_data(self, symbol: str, *, as_of: datetime) -> dict:
        """Summarize US contracts, lobbying, visa applications and patents."""
        as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        frm = (as_of - timedelta(days=730)).date().isoformat()      # ~2yr window
        to = as_of.date().isoformat()

        def data(path):
            try:
                return (self._get(path, symbol=symbol, **{"from": frm, "to": to}) or {}).get("data", []) or []
            except Exception:
                return []

        gov = data("/stock/usa-spending")
        lob = data("/stock/lobbying")
        visa = data("/stock/visa-application")
        pat = data("/stock/uspto-patent")
        gov_top = sorted((g for g in gov if isinstance(g.get("totalValue"), (int, float))),
                         key=lambda g: g["totalValue"], reverse=True)[:3]
        return {
            "gov_contracts": {
                "count": len(gov),
                "total_value": round(sum(g.get("totalValue", 0) or 0 for g in gov), 2),
                "top": [{"recipient": g.get("recipientName"), "value": g.get("totalValue")} for g in gov_top]},
            "lobbying": {
                "count": len(lob),
                "total_amount": round(sum((l.get("income") or l.get("expenses") or 0) for l in lob), 2),
                "latest_year": max((l.get("year") for l in lob if l.get("year")), default=None)},
            "h1b_visa": {"count": len(visa),
                         "by_status": dict(Counter(v.get("caseStatus") for v in visa if v.get("caseStatus")))},
            "patents": {"count": len(pat),
                        "recent_titles": [(p.get("description") or "")[:90] for p in pat[:5]]},
        }
