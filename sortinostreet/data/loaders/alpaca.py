"""Alpaca market data and news for US equities.

The loader uses the IEX feed for equities and reads ALPACA_API_KEY and
ALPACA_SECRET_KEY from the environment. It also provides company and
market-wide news, ETF snapshots and bitcoin spot prices.
"""
from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sortinostreet.core.models import Bar, NewsItem, Quote
from sortinostreet.core.registry import LOADER_REGISTRY
from sortinostreet.core.symbols import normalize_symbol
from sortinostreet.data.loaders.base import DEFAULT_NEWS_WINDOW_DAYS, Loader

_ET = ZoneInfo("America/New_York")

# Alpaca's stock minute rules differ from its daily rules. The strictest
# condition wins. B is volume-only on tapes A/B but a regular price on C.
# https://docs.alpaca.markets/us/docs/market-data-faq#how-are-bars-aggregated
_EXCLUDED_TRADES = frozenset("MQ9")
_VOLUME_ONLY = frozenset("CGHINPRUVWZ47")


def _minute_from_trades(trades, start: datetime, as_of: datetime) -> Bar | None:
    """Use only trades in the observed part of a minute, preserving ties in feed order."""
    priced = []
    volume = 0.0
    count = 0
    for trade in trades:
        ts = trade.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if not start <= ts <= as_of:
            continue
        conditions = trade.conditions or ()
        if not _EXCLUDED_TRADES.isdisjoint(conditions):
            continue
        price, size = trade.price, trade.size
        if not (math.isfinite(price) and math.isfinite(size) and price > 0 and size > 0):
            continue
        volume += size
        count += 1
        if not _VOLUME_ONLY.isdisjoint(conditions) or ("B" in conditions and trade.tape != "C"):
            continue
        priced.append((ts, price, size))

    # Odd lots contribute volume but cannot create a minute on their own.
    if not priced:
        return None
    priced.sort(key=lambda row: row[0])
    prices = [price for _, price, _ in priced]
    vwap = math.fsum(price * size for _, price, size in priced) / math.fsum(size for _, _, size in priced)
    return Bar(timestamp=start, open=prices[0], high=max(prices), low=min(prices), close=prices[-1],
               volume=volume, trade_count=count, vwap=vwap)


def _snapshot_daily_bars(snapshot, as_of: datetime):
    """Return today's bar and the latest earlier-session bar, using their actual dates.

    Alpaca's daily_bar is the LATEST daily bar and previous_daily_bar is the second latest.
    Before a new daily bar exists, these are yesterday and the session before yesterday.
    The field name alone therefore cannot identify today's previous close. Timestamps also
    handle holidays/DST without guessing which weekdays traded. Unknown/future dates are not
    eligible, and a current-session partial close can never become the prior-session close.
    """
    as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
    market_day = as_of.astimezone(_ET).date()
    dated = []
    for name in ("daily_bar", "previous_daily_bar"):
        bar = getattr(snapshot, name, None) if snapshot is not None else None
        stamp = getattr(bar, "timestamp", None) if bar is not None else None
        if isinstance(stamp, str):
            try:
                stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            except ValueError:
                continue
        if not isinstance(stamp, datetime):
            continue
        stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        if stamp <= as_of:
            dated.append((stamp, stamp.astimezone(_ET).date(), bar))
    dated.sort(key=lambda item: item[0], reverse=True)
    current = next((bar for _, day, bar in dated if day == market_day), None)
    previous = next((bar for _, day, bar in dated if day < market_day), None)
    return current, previous


@LOADER_REGISTRY.register("alpaca")
class AlpacaLoader(Loader):
    name = "alpaca"
    markets = {"us_equity"}

    def __init__(self) -> None:
        self._api_key = os.environ.get("ALPACA_API_KEY", "")
        self._secret = os.environ.get("ALPACA_SECRET_KEY", "")
        self._client = None  # lazy: only build on first use

    def is_available(self) -> bool:
        return bool(self._api_key and self._secret)

    def _data_client(self):
        if self._client is None:
            from alpaca.data.historical import StockHistoricalDataClient
            self._client = StockHistoricalDataClient(self._api_key, self._secret)
        return self._client

    def fetch_bars(self, symbol: str, *, start: datetime, end: datetime) -> list[Bar]:
        from alpaca.data.enums import DataFeed, Adjustment
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        # The API includes the end label. Let the SDK paginate the entire range.
        req = StockBarsRequest(symbol_or_symbols=symbol, timeframe=TimeFrame.Minute,
                               start=start, end=end - timedelta(seconds=1),
                               feed=DataFeed.IEX, adjustment=Adjustment.RAW)
        resp = self._data_client().get_stock_bars(req)
        bars = []
        for b in resp.data.get(symbol, []):
            ts = b.timestamp
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if start <= ts < end:
                bars.append(Bar(timestamp=ts, open=b.open, high=b.high, low=b.low,
                                close=b.close, volume=b.volume, vwap=getattr(b, "vwap", None),
                                trade_count=getattr(b, "trade_count", None)))
        return bars

    def fetch_current_minute(self, symbol: str, *, as_of: datetime) -> Bar | None:
        """Build the active stock or ETF minute after the provider checks session hours."""
        from alpaca.common.enums import Sort
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockTradesRequest

        symbol = normalize_symbol(symbol)
        if not symbol or ":" in symbol or "/" in symbol:
            return None
        start = as_of.replace(second=0, microsecond=0)
        # Bound the query itself to the observation instant. The SDK paginates
        # without a limit and converts nanosecond trade times to microseconds.
        request = StockTradesRequest(symbol_or_symbols=symbol, start=start, end=as_of,
                                     feed=DataFeed.IEX, sort=Sort.ASC)
        trades = self._data_client().get_stock_trades(request).data.get(symbol, [])
        return _minute_from_trades(trades, start, as_of)

    def fetch_quote(self, symbol: str, *, as_of: datetime) -> Quote:
        return self.fetch_quotes([symbol], as_of=as_of)[symbol]

    def fetch_quotes(self, symbols: list[str], *, as_of: datetime) -> dict[str, Quote]:
        """Batch snapshot — one round-trip for all symbols: latest quote + last trade +
        today's bar + previous close. `last` (last trade) is the headline price; bid/ask can
        be stale/zero off-hours so callers should sanity-check the spread."""
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockSnapshotRequest

        as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        snaps = self._data_client().get_stock_snapshot(
            StockSnapshotRequest(symbol_or_symbols=list(symbols), feed=DataFeed.IEX))
        out: dict[str, Quote] = {}
        for sym, s in (snaps or {}).items():
            if s is None:
                continue
            lq, lt = s.latest_quote, s.latest_trade
            db, pdb = _snapshot_daily_bars(s, as_of)
            fallback_bar = db if db is not None else pdb
            last = (lt.price if lt else None) or (fallback_bar.close if fallback_bar else None) or 0.0
            # A fresh bid/ask cannot date a stale fallback close as a new trade.
            ts = lt.timestamp if lt else None
            if ts is not None and ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            out[sym] = Quote(
                symbol=sym, bid=(lq.bid_price if lq else 0.0) or 0.0,
                ask=(lq.ask_price if lq else 0.0) or 0.0, last=last, as_of=as_of, quote_ts=ts,
                bid_size=(lq.bid_size if lq else None), ask_size=(lq.ask_size if lq else None),
                day_open=(db.open if db else None), day_high=(db.high if db else None),
                day_low=(db.low if db else None), volume=(db.volume if db else None),
                prev_close=(pdb.close if pdb else None))
        return out

    # ── news (Benzinga via Alpaca; full text + deep history, single-source) ──────
    def _news_client(self):
        from alpaca.data.historical.news import NewsClient
        return NewsClient(self._api_key, self._secret)

    def fetch_news(self, symbol: str, *, as_of: datetime, since: datetime | None = None) -> list[NewsItem]:
        return self._news(symbols=symbol, as_of=as_of, since=since)

    def fetch_macro_news(self, *, as_of: datetime, since: datetime | None = None) -> list[NewsItem]:
        # Omit symbols to include Alpaca's general stream in the market-wide merge.
        return self._news(symbols=None, as_of=as_of, since=since)

    # These proxies report ETF prices. Use change_pct for directional moves
    # and the yield_curve view for Treasury yields.
    _MACRO_PROXY_ETFS = {
        "VIXY": ("VIXY", "VIXY ETF — VIX short-term futures (equity volatility / fear gauge); price is the ETF NAV, NOT the CBOE VIX level, and it decays over time"),
        "UUP":  ("UUP",  "UUP ETF — US dollar index (bullish USD); price is the ETF NAV (~$28), not the DXY level (~104)"),
        "USO":  ("USO",  "USO ETF — WTI crude oil futures; price is the ETF NAV, not the per-barrel oil price"),
        "GLD":  ("GLD",  "GLD ETF — gold bullion; price is the ETF NAV (~1/10 of the gold spot price per oz), not the spot price"),
        "SLV":  ("SLV",  "SLV ETF — silver bullion; price is the ETF NAV (~silver spot price per oz), not futures"),
    }
    # BTC is handled separately (real crypto spot, not the IBIT ETF) — see _fetch_btc_spot.

    # US equity-index ETFs — the canonical broad-market read (S&P 500 / Nasdaq-100 / Dow).
    # Separate view from the macro proxies above because these ARE the risk asset, not a
    # regime signal about it. ETF prices, not index levels.
    _INDEX_ETFS = {
        "SPY": ("SPY", "SPY ETF — S&P 500 tracker (large-cap US equities); price is the ETF NAV (~1/10 of the index in points), not the index level"),
        "QQQ": ("QQQ", "QQQ ETF — Nasdaq-100 tracker (large-cap tech/growth); price is the ETF NAV, not the index level"),
        "DIA": ("DIA", "DIA ETF — Dow Jones Industrials tracker (30 blue chips); price is the ETF NAV (~1/100 of the index), not the index level"),
    }

    def _snapshot_to_proxy(self, snap, tic: str, meaning: str, *, as_of: datetime | None = None) -> dict:
        """Common builder for market_proxies / equity_indices entries — same snapshot, same shape."""
        last_trade = getattr(snap, "latest_trade", None) if snap else None
        _, prev_bar = _snapshot_daily_bars(snap, as_of or datetime.now(timezone.utc))
        last_px = getattr(last_trade, "price", None) if last_trade else None
        prev_close = getattr(prev_bar, "close", None) if prev_bar else None
        ts = getattr(last_trade, "timestamp", None) if last_trade else None
        if last_px is None:
            return {"note": "unavailable"}
        change_pct = (round((last_px / prev_close - 1) * 100, 3)
                      if (prev_close and last_px is not None) else None)
        return {"price": round(float(last_px), 4), "meaning": meaning,
                "prev_close": round(float(prev_close), 4) if prev_close else None,
                "change_pct": change_pct,
                "as_of": ts.isoformat() if ts is not None else None}

    def fetch_market_proxies(self, *, as_of: datetime | None = None) -> dict:
        """Macro proxies via Alpaca's ETF snapshots — same feed as get_quote, no rate limits.
        Each entry carries `price` (the ETF's traded NAV), `prev_close`, `change_pct`, a
        `meaning` gloss, and an `as_of` (last-trade timestamp). Read direction off `change_pct`.
        BTC is real crypto spot ($/coin), not the IBIT ETF (see _fetch_btc_spot)."""
        out = self._fetch_proxy_set(self._MACRO_PROXY_ETFS, as_of=as_of)
        btc = self._fetch_btc_spot()
        if btc:
            out["BTC"] = btc
        return out

    def _fetch_btc_spot(self) -> dict | None:
        """Real BTC/USD spot from the crypto feed ($/coin, 24/7). Same {price, prev_close,
        change_pct, meaning, as_of} shape as the ETF proxies; prev_close is the prior daily
        bar's close so change_pct is the day-over-day move."""
        try:
            from alpaca.data.historical.crypto import CryptoHistoricalDataClient
            from alpaca.data.requests import CryptoLatestBarRequest, CryptoBarsRequest
            from alpaca.data.timeframe import TimeFrame
            from datetime import timedelta
            c = CryptoHistoricalDataClient(self._api_key, self._secret)
            bars = c.get_crypto_latest_bar(CryptoLatestBarRequest(symbol_or_symbols="BTC/USD"))
            b = bars.get("BTC/USD") if isinstance(bars, dict) else None
            if b is None:
                return None
            px = float(b.close)
            ts = getattr(b, "timestamp", None)
            # prior daily close for change_pct: pull ~3 daily bars, take the one before today
            prev_close = None
            try:
                start = (ts or None)
                if start is not None:
                    req = CryptoBarsRequest(symbol_or_symbols="BTC/USD", timeframe=TimeFrame.Day,
                                            start=start - timedelta(days=3))
                    daily = c.get_crypto_bars(req).data.get("BTC/USD", [])
                    closes = [float(x.close) for x in daily]
                    if len(closes) >= 2:
                        prev_close = closes[-2]      # bar before the current day
            except Exception:
                prev_close = None
            change_pct = round((px / prev_close - 1) * 100, 3) if prev_close else None
            return {"price": round(px, 2),
                    "meaning": "BTC/USD — real bitcoin spot price ($/coin, 24/7), not an ETF",
                    "prev_close": round(prev_close, 2) if prev_close else None,
                    "change_pct": change_pct,
                    "as_of": ts.isoformat() if ts is not None else None}
        except Exception:
            return None

    def fetch_equity_indices(self, *, as_of: datetime | None = None) -> dict:
        """The big-three US equity index ETFs (S&P 500 / Nasdaq-100 / Dow). Same shape as
        market_proxies; separate so the agent can ask for `regime signals` vs `risk asset
        prices` independently. Both views share the snapshot endpoint and the IEX feed."""
        return self._fetch_proxy_set(self._INDEX_ETFS, as_of=as_of)

    def _fetch_proxy_set(self, etfs: dict, *, as_of: datetime | None = None) -> dict:
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockSnapshotRequest
        symbols = [tic for tic, _ in etfs.values()]
        as_of = as_of or datetime.now(timezone.utc)
        try:
            snaps = self._data_client().get_stock_snapshot(
                StockSnapshotRequest(symbol_or_symbols=symbols, feed=DataFeed.IEX)) or {}
        except Exception:
            return {k: {"note": "unavailable"} for k in etfs}
        return {k: self._snapshot_to_proxy(snaps.get(t), t, m, as_of=as_of)
                for k, (t, m) in etfs.items()}

    def _news(self, *, symbols, as_of: datetime, since: datetime | None) -> list[NewsItem]:
        from alpaca.data.requests import NewsRequest
        as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        frm = since or (as_of - timedelta(days=DEFAULT_NEWS_WINDOW_DAYS))
        kwargs = {"start": frm, "end": as_of, "limit": 50, "include_content": False}
        if symbols:
            kwargs["symbols"] = symbols
        resp = self._news_client().get_news(NewsRequest(**kwargs))
        items = resp.news if hasattr(resp, "news") else resp.data.get("news", [])
        out: list[NewsItem] = []
        for n in items:
            pub = n.created_at
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=timezone.utc)
            if pub > as_of or pub < frm:
                continue
            out.append(NewsItem(
                headline=n.headline or "", summary=n.summary or "",
                source=getattr(n, "source", "benzinga") or "benzinga", published_at=pub,
                url=getattr(n, "url", None) or None, symbols=tuple(getattr(n, "symbols", []) or ())))
        out.sort(key=lambda x: x.published_at, reverse=True)
        return out
