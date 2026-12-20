"""Paper trading data providers.

LiveMarketData routes bars, quotes, news, fundamentals and macro data through
a shared loader registry. News merges available sources before filtering and
applying limits. Quotes can use the fundamentals profile for shares outstanding.
LiveOptionData reads Alpaca's option feed.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
import logging
from zoneinfo import ZoneInfo

from sortinostreet.core.market_data import MarketData, NoDataSourceError
from sortinostreet.core.models import Bar, Bars, NewsItem, OptionContract, Quote
from sortinostreet.core.option_data import OptionData
from sortinostreet.core.registry import LOADER_REGISTRY, OPTION_REGISTRY, validate_loader_markets
from sortinostreet.data.loaders.base import Loader
from sortinostreet.data.minutes import minute_frame
from sortinostreet.data.news_time import as_utc
from sortinostreet.data.providers import asof
from sortinostreet.data.providers.newsmerge import dedup_sort
from sortinostreet.markets.profile import DataRouting
from sortinostreet.markets.us_equity_hours import RegularSchedule, recent_sessions

log = logging.getLogger(__name__)


def _to_date(s):
    """Parse an ISO-ish date string ('2026-03-28', '2026-03-28T..') to date, else None."""
    try:
        return datetime.fromisoformat(str(s)[:10]).date()
    except Exception:
        return None


# fundamentals view projectors: carve a lean or a deep slice out of a section's full fetch
def _proj_analyst(d):
    return {"consensus": d["consensus"]} if d.get("consensus") else {}


def _proj_earnings_history(d):
    # accept either source's key: yfinance uses `history`, finnhub uses `surprise_history`
    # (same shape: period/estimate/actual-or-reported/surprise_pct). Normalize to `history`.
    hist = d.get("history") or d.get("surprise_history")
    return {"history": hist} if hist else {}


def _proj_calendar(d):
    """Keep calendar dates in the shared {date, when} representation.

    EPS/revenue forecasts belong to financials.next_quarter. days_away remains
    backtest-only because it requires a fixed as_of."""
    out = dict(d)
    ne = out.get("next_earnings")
    if isinstance(ne, dict):
        keep = {"date": ne.get("date")}
        if ne.get("when"):
            keep["when"] = ne["when"]
        out["next_earnings"] = keep
    elif isinstance(ne, str) and ne:
        out["next_earnings"] = {"date": ne}
    return out


class _LoaderRouter:
    """Shared routing plumbing: lazy loader instances + the fall-through resolver.
    Every feed composes ONE of these (constructed by the facade), so they share a
    loader-instance cache and the identical fallback semantics."""

    def __init__(self, routing: DataRouting, market: str) -> None:
        self.routing = routing
        self.market = market
        self._loaders: dict[str, Loader] = {}      # name -> instance (lazy)

    def loader(self, name: str) -> Loader:
        if name not in self._loaders:
            self._loaders[name] = LOADER_REGISTRY.create(name)
        return self._loaders[name]

    def resolve(self, data_type: str, chain: list[str], call, accept=None):
        """Try each loader in `chain`; return the first ACCEPTED success. `call(loader)`
        does the fetch; `accept(result)` (optional) decides whether a non-error
        result is good enough or we should keep falling back (e.g. empty bars after
        hours -> try the next source). Skips unavailable/unsupporting loaders. If
        no loader is accepted, returns the last non-error result if any, else
        raises with the last upstream error."""
        last_err: Exception | None = None
        soft_result = None
        soft_seen = False
        for name in chain:
            loader = self.loader(name)
            if not loader.supports(data_type) or not loader.is_available():
                continue
            try:
                result = call(loader)
            except Exception as e:               # hard error -> next source
                last_err = e
                continue
            if accept is None or accept(result):
                return result
            soft_result, soft_seen = result, True   # remember, keep trying
        if soft_seen:                            # all soft-missed: empty is valid data
            return soft_result
        raise NoDataSourceError(
            f"no loader served {data_type!r} for {self.market!r} "
            f"(chain={chain}); last error: {last_err!r}"
        )


def _bar_windows(end: datetime, market_tz: str, width: int | None, lookback: int):
    """Request whole sessions newest first, expanding into older sessions on sparse tapes."""
    sessions = [s for s in recent_sessions(end.date(), market_tz) if s.opens_at < end]
    first = len(sessions)
    remaining = lookback
    while first and remaining > 0:
        first -= 1
        session = sessions[first]
        minutes = int((min(end, session.closes_at) - session.opens_at).total_seconds() // 60)
        remaining -= 1 if width is None else (minutes + width - 1) // width

    # One spare session often covers sparse minutes without another round trip.
    size = len(sessions) - first + 1
    while sessions:
        # Keep SDK pagination bounded in memory even for 500 daily bars.
        size = min(size, 30)
        yield sessions[-size:]
        sessions = sessions[:-size]
        size *= 2


class LiveBarsFeed:
    """Route minute history and quote snapshots through the configured providers."""

    def __init__(self, router: _LoaderRouter, market: str, filecache, ttls: dict,
                 market_tz: str) -> None:
        self._router = router
        self._market = market
        self._filecache = filecache
        self._ttls = ttls
        self._market_tz = market_tz
        self._shares_lookup = None          # set by facade: (symbol, as_of) -> shares|None

    def get_bars(self, symbol, timeframe, lookback, *, as_of: datetime) -> Bars:
        width = asof.timeframe_minutes(timeframe)
        if as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=timezone.utc)
        now = as_of.astimezone(ZoneInfo(self._market_tz))
        start = now.replace(second=0, microsecond=0)
        session = recent_sessions(now.date(), self._market_tz)[-1]
        active = session.contains(now) and not symbol.startswith("O:")

        def observe(loader):
            # Only closed source minutes enter the cache. Refresh time and sales
            # on every call, including a repeat within the same wall-clock minute.
            if not active:
                return self._history(loader, symbol, timeframe, width, lookback, as_of, start)

            current = None
            try:
                current = loader.fetch_current_minute(symbol, as_of=now)
            except Exception as exc:
                # A feed may provide history without access to real-time trades.
                log.debug("Current minute unavailable from %s (%s)", loader.name, type(exc).__name__)
            if not isinstance(current, Bar) or current.timestamp != start:
                history = self._history(loader, symbol, timeframe, width, lookback, as_of, start)
                return replace(history, current_minute="unavailable")

            # The first observed trade can precede any available bar history.
            elapsed = int((start - session.opens_at).total_seconds() // 60)
            new_bucket = elapsed == 0 or (width is not None and elapsed % width == 0)
            history = Bars(symbol, timeframe, [], as_of)
            needed = lookback - 1 if new_bucket else lookback
            if needed:
                try:
                    history = self._history(loader, symbol, timeframe, width, needed, as_of, start)
                except Exception:
                    # A current print alone cannot represent the earlier
                    # minutes of a bucket that already started.
                    if not new_bucket:
                        raise
            return asof.with_current_minute(history, current, session, lookback)

        try:
            return self._router.resolve("bars", self._router.routing.bars, observe,
                                        accept=lambda b: bool(b.bars))
        except NoDataSourceError:
            if not active:
                raise
            # Still allow the tool to show a separately routed quote.
            return Bars(symbol, timeframe, [], as_of, current_minute="unavailable")

    def _history(self, loader, symbol, timeframe, width, lookback, as_of, end):
        def read(sessions):
            schedule = RegularSchedule(end.tzinfo, {s.trade_date: s for s in sessions})
            start, stop = sessions[0].opens_at, min(end, sessions[-1].closes_at)
            rows = loader.fetch_bars(symbol, start=start, end=stop)
            return asof.market_bars(minute_frame(rows, start, stop), symbol, timeframe, lookback,
                                    as_of=as_of, visible_until=end, schedule=schedule)

        # Reuse earlier sessions for up to a day. The most recent history
        # must also pass the configured TTL within the same minute.
        key = f"{self._market}:minute-bars:{loader.name}:{symbol}:{timeframe}:{lookback}"
        ttl = self._ttls.get("bars", 0)
        cache = self._filecache if ttl > 0 else None
        hit = cache.get(key, 86400) if cache else None
        windows = _bar_windows(end, self._market_tz, width, lookback)
        latest = next(windows)
        today = latest[-1]
        result = None
        if hit and hit.as_of <= as_of:
            cached = hit.as_of.astimezone(end.tzinfo)
            if cached.replace(second=0, microsecond=0) == end and (as_of - hit.as_of).total_seconds() < ttl:
                return replace(hit, as_of=as_of)
            # Refresh the entire active session, including late or revised prints.
            if today.trade_date == end.date() == cached.date() and len(hit.bars) == lookback:
                previous = [b for b in hit.bars if b.timestamp < today.opens_at]
                current = read([today])
                if current.bars and len(previous) + len(current.bars) >= lookback:
                    result = replace(current, bars=(previous + current.bars)[-lookback:])

        if result is None:
            result = read(latest)
            for older in windows:
                if not result.bars or len(result.bars) == lookback:
                    break
                batch = read(older)
                if not batch.bars:
                    break
                result = replace(result, bars=(batch.bars + result.bars)[-lookback:])
        if cache and result.bars:
            cache.set(key, result)
        return result

    def get_quote(self, symbol, *, as_of: datetime) -> Quote:
        q = self.get_quotes([symbol], as_of=as_of).get(symbol)
        if q is None:
            raise NoDataSourceError(f"no loader served quote for {symbol!r} (chain={self._router.routing.quote})")
        return q

    def get_quotes(self, symbols, *, as_of: datetime) -> dict:
        """Batch snapshot — fresh (no cache). Walks the quote chain; each loader's batch
        fetch fills symbols it can, the rest fall through to the next source."""
        out: dict = {}
        remaining = list(dict.fromkeys(symbols))          # dedup, preserve order
        for name in self._router.routing.quote:
            if not remaining:
                break
            ld = self._router.loader(name)
            if not ld.supports("quote") or not ld.is_available():
                continue
            try:
                res = ld.fetch_quotes(remaining, as_of=as_of) or {}
            except Exception:
                continue
            for s, q in res.items():
                if q is not None:
                    out[s] = q
            remaining = [s for s in remaining if s not in out]
        self._attach_shares(out, as_of)
        return out

    def _attach_shares(self, out: dict, as_of: datetime) -> None:
        """Join shares_outstanding (for turnover%) onto each quote. Sourced from the
        slow-moving `profile` section (cached ~24h), so it's best-effort and never blocks
        or fails a quote — a missing value just leaves turnover% null downstream."""
        if self._shares_lookup is None:
            return
        for s, q in list(out.items()):
            if q is None or q.shares_outstanding is not None:
                continue
            try:
                so = self._shares_lookup(s, as_of)
                if isinstance(so, (int, float)) and so > 0:
                    out[s] = replace(q, shares_outstanding=float(so))
            except Exception:
                continue


class LiveNewsFeed:
    """Per-symbol + market-wide news: MERGE every source in the chain -> dedup/sort ->
    slice. The merged (and, for macro, filtered) result is cached for the news TTL.
    `macro_filter.keep` (list->list) is applied to the macro feed only."""

    _NEWS_CAP = 20            # max stored / returnable per category
    _AV_TTL = 21600           # Six-hour source cache for Alpha Vantage news.

    def __init__(self, router: _LoaderRouter, newscache, ttls: dict, macro_filter) -> None:
        self._router = router
        self._newscache = newscache
        self._ttls = ttls
        self._macro_filter = macro_filter

    def get_news(self, symbol, *, as_of: datetime, since: datetime | None = None, limit: int = 5) -> list[NewsItem]:
        return self._news("stock", symbol, "news", self._router.routing.news, as_of, since, limit,
                          lambda ld: ld.fetch_news(symbol, as_of=as_of, since=since))

    def get_macro_news(self, *, as_of: datetime, since: datetime | None = None, limit: int = 5) -> list[NewsItem]:
        return self._news("macro", None, "macro_news", self._router.routing.macro_news, as_of, since, limit,
                          lambda ld: ld.fetch_macro_news(as_of=as_of, since=since),
                          keep=self._macro_filter.keep)

    def _news(self, category, symbol, data_type, chain, as_of, since, limit, call, keep=None) -> list[NewsItem]:
        limit = max(1, min(int(limit), self._NEWS_CAP))
        lo, hi = as_utc(since) if since else None, as_utc(as_of)

        def visible(item):
            published = as_utc(item.published_at)
            return published <= hi and (lo is None or published >= lo)

        # fast path: the merged (and, for macro, filtered) result is cached for the news TTL
        if self._newscache is not None:
            hit = self._newscache.get(category, symbol, since, self._ttls.get("news", 0))
            if hit is not None and all(visible(item) for item in hit):
                return hit[:limit]
        # MERGE every available source in the chain — news benefits from breadth, and
        # "most recent N" must be global, not whichever source happened to be first.
        merged: list[NewsItem] = []
        for name in chain:
            loader = self._router.loader(name)
            if not loader.supports(data_type) or not loader.is_available():
                continue
            merged.extend(self._source_items(name, category, symbol, since, lambda l=loader: call(l)))
        items = dedup_sort([item for item in merged if visible(item)])
        if keep is not None:                          # macro relevance filter (data.macro_news_filter)
            items = keep(items)                       # list -> list
        items = items[:self._NEWS_CAP]
        if self._newscache is not None and items:
            self._newscache.set(category, symbol, since, items)
        return items[:limit]

    def _source_items(self, name, category, symbol, since, fetch) -> list[NewsItem]:
        """Fetch one source without interrupting the merge on failure.

        When caching is enabled, Alpha Vantage uses a longer refresh interval.
        An empty or failed request preserves the last nonempty batch.
        """
        if name != "alpha_vantage" or self._newscache is None:
            try:
                return fetch()
            except Exception:
                return []
        av_cat = f"_av/{category}"
        fresh = self._newscache.get(av_cat, symbol, since, self._AV_TTL)
        if fresh is not None:                 # within 6h -> reuse, spend no quota
            return fresh
        try:
            items = fetch()
        except Exception:
            items = []
        if items:                             # got data -> refresh AV cache
            self._newscache.set(av_cat, symbol, since, items)
            return items
        return self._newscache.get(av_cat, symbol, since, float("inf")) or []  # limited -> last good


class LiveFundamentals:
    """Sectioned fundamentals. DEFAULT (lean) = profile/valuation/financials/analyst/
    ownership/calendar. DEEP views surfaced only on demand (estimates/insider/research/
    alt_data/earnings_history/institutional_holders/analyst_changes), which the
    fundamentals skill documents. A view projects fields out of an underlying section's
    full fetch — so lean + deep can share one loader call. Owns the per-call section memo."""

    # view -> (underlying section_key, projector|None)
    _VIEW_SPEC = {
        "profile": ("profile", None),
        "valuation": ("valuation", None),
        "financials": ("financials", None),
        "analyst": ("analyst", _proj_analyst),
        "ownership": ("ownership", None),
        "insider": ("insider", None),
        "estimates": ("estimates", None),
        "calendar": ("calendar", _proj_calendar),
        # deep (not in default; reachable via explicit view, guided by the fundamentals skill)
        "research": ("research", None),
        "alt_data": ("alt_data", None),
        "earnings_history": ("earnings", _proj_earnings_history),
        "institutional_holders": ("institutional_holders", None),
        "analyst_changes": ("analyst_changes", None),
    }
    _DEFAULT_VIEWS = ["profile", "valuation", "financials", "analyst", "ownership", "calendar"]
    _FAST_TTL = {"valuation", "analyst", "calendar", "insider", "estimates",
                 "analyst_changes", "earnings_history"}   # 6h; everything else 24h
    _FUND_TTL_DEFAULT = 86400
    _FUND_MERGE = {"calendar", "analyst", "profile"}   # composite across sources (union keys), not first-wins
    _UNAVAILABLE = {"note": "unavailable"}

    def __init__(self, router: _LoaderRouter, fundcache) -> None:
        self._router = router
        self._fundcache = fundcache
        self._section_memo: dict = {}               # (symbol,section)->(as_of,result): dedup within a call

    def get_fundamentals(self, symbol, *, as_of: datetime, view=None) -> dict:
        return {v: self._fund_view(symbol, v, as_of) for v in self._normalize_view(view)}

    def shares_at(self, symbol, as_of):
        """shares_outstanding from the profile section — the quote feed's turnover% input."""
        prof = self._resolve_section(symbol, "profile", as_of)
        so = prof.get("shares_outstanding") if isinstance(prof, dict) else None
        return so if isinstance(so, (int, float)) else None

    def _normalize_view(self, view) -> list[str]:
        if view is None:
            return list(self._DEFAULT_VIEWS)
        if isinstance(view, str):
            view = [v.strip() for v in view.split(",") if v.strip()]
        valid = [v for v in view if v in self._VIEW_SPEC]
        return valid or list(self._DEFAULT_VIEWS)

    def _fund_view(self, symbol, view, as_of) -> dict:
        ttl = 21600 if view in self._FAST_TTL else self._FUND_TTL_DEFAULT
        if self._fundcache is not None:
            hit = self._fundcache.get(symbol, view, ttl)
            if hit is not None:
                return hit
        section, proj = self._VIEW_SPEC[view]
        data = self._resolve_section(symbol, section, as_of)
        if data is not self._UNAVAILABLE and proj is not None:
            data = proj(data) or self._UNAVAILABLE
        if self._fundcache is not None and data is not self._UNAVAILABLE:
            self._fundcache.set(symbol, view, data)
        return data

    def _resolve_section(self, symbol, section, as_of) -> dict:
        # in-memory memo (keyed by symbol+section, valid for one as_of) so a section fetched
        # by two views in the same call — notably `calendar`, used by both the calendar view
        # and financials.next_quarter — is fetched once.
        memo_key = (symbol, section)
        cached = self._section_memo.get(memo_key)
        if cached is not None and cached[0] == as_of:
            return cached[1]
        result = self._resolve_section_impl(symbol, section, as_of)
        self._section_memo[memo_key] = (as_of, result)
        return result

    def _resolve_section_impl(self, symbol, section, as_of) -> dict:
        routing = self._router.routing
        if section == "financials":
            chain, data_type = routing.fundamentals, "fundamentals"
            call = lambda ld: self._fin_to_dict(ld.fetch_fundamentals(symbol, as_of=as_of))
        else:
            chain, data_type = routing.fundamentals_sections.get(section, []), section
            call = lambda ld: getattr(ld, f"fetch_{section}")(symbol, as_of=as_of)
        merge = section in self._FUND_MERGE
        merged: dict = {}
        result = None
        for name in chain:
            ld = self._router.loader(name)
            if not ld.supports(data_type) or not ld.is_available():
                continue
            try:
                res = call(ld)
            except Exception:
                continue
            if not res:
                continue
            if not merge:
                result = res                # first success wins
                break
            for k, v in res.items():        # composite: union keys, first source wins on conflict
                merged.setdefault(k, v)
        if merge:
            result = merged or None
        if result is None:
            return self._UNAVAILABLE
        # financials: attach this reported quarter's beat/miss + the next quarter's expectation
        if section == "financials":
            est = self._financials_estimate(symbol, as_of) or {}
            rev_est = self._financials_revenue_estimate(symbol, result.get("period_end"), as_of)
            rev_act = result.get("revenue")     # flattened by _fin_to_dict
            if rev_est:
                est["revenue_estimate"] = rev_est
                if isinstance(rev_act, (int, float)) and rev_est:
                    est["revenue_actual"] = rev_act
                    est["revenue_surprise_pct"] = round((rev_act - rev_est) / rev_est * 100, 3)
            if est:
                result = {**result, "vs_estimate": est}
            nxt = self._financials_next(symbol, as_of)
            if nxt:
                result = {**result, "next_quarter": nxt}
        # Supplement calendars missing dividends from a corporate actions source.
        if section == "calendar" and not result.get("dividends"):
            ca = self._calendar_actions_fallback(symbol, as_of)
            if ca:
                result = {**result, **ca}
        return result

    def _calendar_actions_fallback(self, symbol, as_of) -> dict:
        for name in self._router.routing.fundamentals_sections.get("calendar", []):
            ld = self._router.loader(name)
            if not ld.supports("corporate_actions") or not ld.is_available():
                continue
            try:
                ca = ld.fetch_corporate_actions(symbol, as_of=as_of) or {}
            except Exception:
                continue
            if ca:
                return ca
        return {}

    def _financials_revenue_estimate(self, symbol, period_end, as_of):
        """Look up the reported quarter's revenue consensus by period end."""
        pe = _to_date(period_end)
        if pe is None:
            return None
        for name in self._router.routing.fundamentals_sections.get("estimates", []):
            ld = self._router.loader(name)
            if not ld.supports("quarter_estimates") or not ld.is_available():
                continue                                       # yfinance lacks it -> straight to AV
            try:
                quarters = ld.fetch_quarter_estimates(symbol, as_of=as_of) or {}
            except Exception:
                continue
            for d, vals in quarters.items():
                qd = _to_date(d)
                if qd and abs((qd - pe).days) <= 15 and isinstance(vals.get("revenue_estimate"), (int, float)):
                    return vals["revenue_estimate"]
        return None

    def _financials_estimate(self, symbol, as_of) -> dict | None:
        """Most-recent reported quarter's EPS estimate vs actual (beat/miss). Uses the SAME
        earnings chain as the earnings_history view, so the numbers stay consistent."""
        for name in self._router.routing.fundamentals_sections.get("earnings", []):
            ld = self._router.loader(name)
            if not ld.supports("earnings") or not ld.is_available():
                continue
            try:
                e = ld.fetch_earnings(symbol, as_of=as_of) or {}
            except Exception:
                continue
            hist = e.get("surprise_history") or e.get("history") or []
            if hist:
                h = hist[0]                 # newest first
                actual = h.get("actual") if h.get("actual") is not None else h.get("reported")
                est = h.get("estimate")
                sp = h.get("surprise_pct")
                # surprise% explodes when the estimate is ~0 (e.g. 0.01 -> +2000%); null it out
                if isinstance(est, (int, float)) and abs(est) < 0.05:
                    sp = None
                # `adj_` = analyst (adjusted / non-GAAP) basis — distinct from line_items.eps (GAAP)
                return {"adj_eps_estimate": est, "adj_eps_actual": actual, "adj_eps_surprise_pct": sp}
        return None

    def _financials_next(self, symbol, as_of) -> dict | None:
        """Next reporting date + consensus EPS/revenue — reuses the calendar section's
        already-resolved (memoised) fetch instead of calling fetch_calendar again."""
        cal = self._resolve_section(symbol, "calendar", as_of)
        ne = cal.get("next_earnings") if isinstance(cal, dict) else None
        if isinstance(ne, dict) and ne.get("date"):
            return {"date": ne.get("date"), "eps_estimate": ne.get("eps_avg"),
                    "revenue_estimate": ne.get("revenue_avg")}
        return None

    @staticmethod
    def _fin_to_dict(f) -> dict:
        """Flatten statement line items alongside fiscal-period and filing metadata."""
        out = {"fiscal_period": f.fiscal_period,
               "period_end": f.period_end.isoformat()[:10] if f.period_end else None,
               "filing_date": f.filing_date.isoformat()[:10] if f.filing_date else None}
        out.update(f.line_items or {})
        return out


class LiveMacro:
    """Cache intraday Alpaca ETF and bitcoin snapshots for 30 seconds.

    Alpha Vantage yields and commodities use a daily cache interval.
    """

    _MACRO_TTL = {"yield_curve": 86400, "commodities": 86400,
                  "market_proxies": 30, "equity_indices": 30}
    # Default = the first-tier regime read: risk assets (equity_indices), the vol/FX/
    # commodity/crypto complex (market_proxies), and rates (yield_curve — Treasury yields
    # + inversion drive stocks/bonds, so they belong in the default, not behind an opt-in).
    # commodities stays opt-in (WTI/Brent/NatGas overlap market_proxies' USO/oil read).
    _MACRO_DEFAULT = ["market_proxies", "equity_indices", "yield_curve"]
    _UNAVAILABLE = {"note": "unavailable"}

    # Per-view recovery hints so the agent knows WHY unavailable + WHAT to do next.
    _MACRO_REASON = {
        "yield_curve":    ("rates data temporarily unavailable",
                           "retry later; in the meantime bond ETF prices (TLT long duration, IEF 10y, SHY short) via get_quote are a coarse proxy"),
        "commodities":    ("commodities data temporarily unavailable",
                           "retry later; or read market_proxies (USO for crude, GLD for gold) for an ETF-based read"),
        "market_proxies": ("proxy snapshot temporarily unavailable",
                           "retry; transient failures self-resolve"),
        "equity_indices": ("index snapshot temporarily unavailable",
                           "retry; a total miss is transient"),
    }

    def __init__(self, router: _LoaderRouter, fundcache) -> None:
        self._router = router
        self._fundcache = fundcache

    def get_macro(self, *, as_of: datetime, view=None) -> dict:
        # Strict view validation: silently dropping unknown names (or a wrong type) would let
        # the agent ship a typo and never know. Return an explicit error so the next call is
        # right — and tell the agent what the valid values are, not just that it failed.
        if view is None:
            views = list(self._MACRO_DEFAULT)
        else:
            if isinstance(view, str):
                requested = [v.strip() for v in view.split(",") if v.strip()]
            elif isinstance(view, (list, tuple)):
                requested = [str(v).strip() for v in view if str(v).strip()]
            else:
                return {"error": f"`view` must be a list of strings (or omitted); got {type(view).__name__}",
                        "reason": "invalid_view_type",
                        "valid": sorted(self._MACRO_TTL)}
            invalid = [v for v in requested if v not in self._MACRO_TTL]
            if invalid:
                return {"error": f"unknown view(s): {invalid}", "reason": "invalid_view",
                        "valid": sorted(self._MACRO_TTL), "invalid": invalid}
            views = requested or list(self._MACRO_DEFAULT)
        return {v: self._macro_view(v, as_of) for v in views}

    def _macro_view(self, view: str, as_of: datetime) -> dict:
        ttl = self._MACRO_TTL[view]
        if self._fundcache is not None:
            hit = self._fundcache.get("MACRO", view, ttl)
            if hit is not None:
                return hit
        data = self._macro_fetch(view, as_of) or self._UNAVAILABLE
        # Return partial data for this call and retry on the next request.
        cacheable = data is not self._UNAVAILABLE and not data.get("partial")
        if self._fundcache is not None and cacheable:
            self._fundcache.set("MACRO", view, data)
        if data is self._UNAVAILABLE:
            # Mark the last cached snapshot as stale if a refresh fails.
            if self._fundcache is not None:
                stale = self._fundcache.get("MACRO", view, ttl=float("inf"))
                if stale is not None:
                    return {**stale, "stale": True}
            reason, fix = self._MACRO_REASON.get(view, ("data unavailable", "retry later"))
            return {"note": "unavailable", "reason": reason, "fix": fix}
        return data

    def _macro_fetch(self, view: str, as_of: datetime) -> dict | None:
        if view == "equity_indices":
            return self._equity_indices(as_of)
        if view == "market_proxies":
            # Treasury yields are available separately in the yield_curve view.
            ld = self._router.loader("alpaca")
            if not ld.is_available():
                return None
            try:
                return ld.fetch_market_proxies(as_of=as_of)
            except Exception:
                return None
        ld = self._router.loader("alpha_vantage")
        if not ld.is_available():
            return None
        try:
            if view == "yield_curve":
                return ld.fetch_yield_curve()
            if view == "commodities":
                return ld.fetch_commodities()
        except Exception:
            return None
        return None

    def _equity_indices(self, as_of: datetime) -> dict | None:
        """Return SPY, QQQ and DIA prices and percentage changes as index proxies."""
        alp = self._router.loader("alpaca")
        if not alp.is_available():
            return None
        try:
            res = alp.fetch_equity_indices(as_of=as_of)
            if res:
                return {**res, "source": "etf_proxy",
                        "note": "SPY/QQQ/DIA ETF prices, NOT real index levels — read change_pct."}
            return None
        except Exception:
            return None


class LiveMarketData(MarketData):
    """Paper MarketData facade — composes the per-data-type feeds over a shared loader
    router and forwards the ABC calls. Constructor signature is stable (build_runtime
    wires the caches + macro filter)."""

    # default freshness TTLs (seconds) per data type; tune as needed
    DEFAULT_TTLS = {"bars": 120, "quote": 20, "fundamentals": 86400, "news": 300}

    def __init__(self, routing: DataRouting, market: str, *, market_tz: str = "America/New_York",
                 cache=None, news_cache=None,
                 fund_cache=None, macro_filter=None, ttls: dict | None = None) -> None:
        self._routing = routing
        self._market = market
        ttls = {**self.DEFAULT_TTLS, **(ttls or {})}
        # macro relevance filter (data.macro_news_filter.MacroNewsFilter); default = rule-based
        if macro_filter is None:
            from sortinostreet.data.macro_news_filter import RuleMacroFilter
            macro_filter = RuleMacroFilter()
        # fail fast: every routed loader must declare support for this market
        chains = [routing.bars, routing.quote, routing.fundamentals, routing.news, routing.macro_news]
        chains += list(routing.fundamentals_sections.values())
        for chain in chains:
            for name in chain:
                validate_loader_markets(name, market)
        # one shared router (lazy loader cache) + one feed per data type.
        router = _LoaderRouter(routing, market)
        self._bars = LiveBarsFeed(router, market, cache, ttls, market_tz)
        self._news = LiveNewsFeed(router, news_cache, ttls, macro_filter)
        self._fundamentals = LiveFundamentals(router, fund_cache)
        self._macro = LiveMacro(router, fund_cache)
        # cross-dependency: a quote's shares_outstanding comes from the fundamentals profile.
        self._bars._shares_lookup = self._fundamentals.shares_at

    def get_bars(self, symbol, timeframe, lookback, *, as_of):
        return self._bars.get_bars(symbol, timeframe, lookback, as_of=as_of)

    def get_quote(self, symbol, *, as_of):
        return self._bars.get_quote(symbol, as_of=as_of)

    def get_quotes(self, symbols, *, as_of):
        return self._bars.get_quotes(symbols, as_of=as_of)

    def get_news(self, symbol, *, as_of, since=None, limit=5):
        return self._news.get_news(symbol, as_of=as_of, since=since, limit=limit)

    def get_macro_news(self, *, as_of, since=None, limit=5):
        return self._news.get_macro_news(as_of=as_of, since=since, limit=limit)

    def get_fundamentals(self, symbol, *, as_of, view=None):
        return self._fundamentals.get_fundamentals(symbol, as_of=as_of, view=view)

    def get_macro(self, *, as_of, view=None):
        return self._macro.get_macro(as_of=as_of, view=view)


# ── options (paper): the OptionData half of the paper provider ───────────────────
def parse_occ(symbol: str) -> tuple[str, str, float, str]:
    """OCC symbol -> (underlying, option_type, strike, expiry 'YYYY-MM-DD').
    Layout: <root><YYMMDD><C|P><strike*1000, 8 digits>. e.g. AAPL250117C00150000."""
    symbol = symbol.removeprefix("O:")
    strike = int(symbol[-8:]) / 1000.0
    option_type = "call" if symbol[-9].upper() == "C" else "put"
    yymmdd = symbol[-15:-9]
    expiry = f"20{yymmdd[0:2]}-{yymmdd[2:4]}-{yymmdd[4:6]}"
    underlying = symbol[:-15]
    return underlying, option_type, strike, expiry


def _f(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None

def _ts(v):
    """A vendor timestamp -> aware datetime, or None. Naive values are read as UTC, which is what
    the Alpaca SDK emits when it omits the offset."""
    if v is None or not hasattr(v, "tzinfo"):
        return None
    return v if v.tzinfo is not None else v.replace(tzinfo=timezone.utc)



@OPTION_REGISTRY.register("alpaca")
class LiveOptionData(OptionData):
    """Option chain + quotes via Alpaca's option market data (implements OptionData).

    US-only. Uses the INDICATIVE feed by default so a free/paper account isn't
    rejected for lacking the OPRA subscription. Parses the OCC contract symbol for
    strike/expiry/type, and fills quote + greeks + IV from the snapshot. On error the
    option tools degrade to a structured error dict. Secrets from env
    (ALPACA_API_KEY / ALPACA_SECRET_KEY)."""
    markets = {"us_equity"}

    def __init__(self) -> None:
        import os
        self._key = os.environ.get("ALPACA_API_KEY", "")
        self._secret = os.environ.get("ALPACA_SECRET_KEY", "")
        self._client = None

    def _data(self):
        if self._client is None:
            from alpaca.data.historical.option import OptionHistoricalDataClient
            self._client = OptionHistoricalDataClient(self._key, self._secret)
        return self._client

    def _feed(self):
        try:
            from alpaca.data.enums import OptionsFeed
            return OptionsFeed.INDICATIVE
        except Exception:
            return None

    def get_option_chain(self, underlying, *, as_of, expiration=None, expiration_gte=None,
                         expiration_lte=None, option_type=None, strike_gte=None, strike_lte=None,
                         limit: int | None = 50, with_greeks=True) -> list[OptionContract]:
        # with_greeks is accepted for interface parity with the backtest impl; the Alpaca
        # snapshot bundles greeks in the same round-trip, so there's nothing to skip here.
        from alpaca.data.requests import OptionChainRequest
        kw = {"underlying_symbol": underlying}
        feed = self._feed()
        if feed is not None:
            kw["feed"] = feed
        if expiration:
            kw["expiration_date"] = date.fromisoformat(expiration)
        else:
            if expiration_gte:
                kw["expiration_date_gte"] = date.fromisoformat(expiration_gte)
            if expiration_lte:
                kw["expiration_date_lte"] = date.fromisoformat(expiration_lte)
        if option_type:
            from alpaca.trading.enums import ContractType
            kw["type"] = ContractType(option_type.lower())
        if strike_gte is not None:
            kw["strike_price_gte"] = strike_gte
        if strike_lte is not None:
            kw["strike_price_lte"] = strike_lte

        chain = self._data().get_option_chain(OptionChainRequest(**kw)) or {}
        out: list[OptionContract] = []
        for sym, snap in chain.items():
            out.append(self._to_contract("O:" + sym.removeprefix("O:"), snap, as_of))
        out.sort(key=lambda c: (c.expiry, c.strike, c.option_type))
        return out[:limit]

    def get_option_quote(self, symbol, *, as_of) -> OptionContract:
        q = self.get_option_quotes([symbol], as_of=as_of).get(symbol)
        if q is None:                       # no snapshot — return a bare shell (no quote/greeks)
            underlying, otype, strike, expiry = parse_occ(symbol)
            return OptionContract(symbol=symbol, underlying=underlying, option_type=otype,
                                  strike=strike, expiry=expiry, as_of=as_of)
        return q

    def get_option_quotes(self, symbols, *, as_of) -> dict:
        """Batch latest quotes via the option SNAPSHOT endpoint — richer than the bare
        quote endpoint: fills last trade + greeks + IV (best-effort) in one round-trip."""
        from alpaca.data.requests import OptionSnapshotRequest
        syms = list(dict.fromkeys(symbols))
        if not syms:
            return {}
        # The broker and offline store expose O: symbols, while Alpaca market
        # data accepts only bare OCC. Preserve the caller's keys on the way back.
        upstream = {s: s.removeprefix("O:") for s in syms}
        kw = {"symbol_or_symbols": list(dict.fromkeys(upstream.values()))}
        feed = self._feed()
        if feed is not None:
            kw["feed"] = feed
        snaps = self._data().get_option_snapshot(OptionSnapshotRequest(**kw)) or {}
        out: dict = {}
        for s in syms:
            snap = snaps.get(upstream[s])
            if snap is not None:
                out[s] = self._to_contract(s, snap, as_of)
        return out

    def _to_contract(self, sym, snap, as_of) -> OptionContract:
        underlying, otype, strike, expiry = parse_occ(sym)
        q = getattr(snap, "latest_quote", None)
        t = getattr(snap, "latest_trade", None)
        g = getattr(snap, "greeks", None)
        return OptionContract(
            symbol=sym, underlying=underlying, option_type=otype, strike=strike, expiry=expiry,
            bid=_f(getattr(q, "bid_price", None)) if q else None,
            ask=_f(getattr(q, "ask_price", None)) if q else None,
            last=_f(getattr(t, "price", None)) if t else None,
            implied_volatility=_f(getattr(snap, "implied_volatility", None)),
            delta=_f(getattr(g, "delta", None)) if g else None,
            gamma=_f(getattr(g, "gamma", None)) if g else None,
            theta=_f(getattr(g, "theta", None)) if g else None,
            vega=_f(getattr(g, "vega", None)) if g else None,
            as_of=as_of,
            # WHEN `last` printed. Option trades are sparse in both modes, so the age of `last` is
            # what tells a live price from a day-old one; the backtest fills this from the bar, and
            # leaving it None here would have made paper the only mode that cannot say.
            last_trade_ts=_ts(getattr(t, "timestamp", None)) if t else None,
        )
