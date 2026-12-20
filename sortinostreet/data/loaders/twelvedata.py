"""TwelveData REST bars and quotes for US equities.

Quotes include OHLC and previous_close without bid/ask. API and
rate-limit errors pass control to the next configured source."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from sortinostreet.core.models import Bar, Quote
from sortinostreet.core.registry import LOADER_REGISTRY
from sortinostreet.data.loaders.base import Loader

_BASE = "https://api.twelvedata.com"


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


@LOADER_REGISTRY.register("twelvedata")
class TwelveDataLoader(Loader):
    name = "twelvedata"
    markets = {"us_equity"}

    def __init__(self) -> None:
        self._key = os.environ.get("TWELVEDATA_API_KEY", "")

    def is_available(self) -> bool:
        return bool(self._key)

    def _get(self, ep: str, **params) -> dict:
        """One TD request. Raises on HTTP error (incl. 403 demo-gating / 429 rate cap)
        AND on TD's in-body error envelope, so routing falls back to the next source."""
        import requests
        params["apikey"] = self._key
        r = requests.get(f"{_BASE}/{ep}", params=params, timeout=20)
        r.raise_for_status()
        body = r.json() or {}
        if isinstance(body, dict) and (body.get("status") == "error" or body.get("code")):
            raise RuntimeError(f"twelvedata {ep} error: {body.get('code')} {str(body.get('message',''))[:120]}")
        return body

    def fetch_bars(self, symbol: str, *, start: datetime, end: datetime) -> list[Bar]:
        # Restrict each request to at most 5000 regular minutes even on a full tape.
        bars = []
        cursor, stop = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
        while cursor < stop:
            # Eleven calendar days span at most nine US equity sessions.
            boundary = min(stop, cursor + timedelta(days=11))
            resp = self._get("time_series", symbol=symbol, interval="1min",
                             start_date=cursor.strftime("%Y-%m-%d %H:%M:%S"),
                             end_date=(boundary - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"),
                             outputsize=5000, timezone="UTC", adjust="none", prepost="false")
            for v in reversed(resp.get("values") or []):
                ts = self._parse_dt(v.get("datetime"))
                if ts is None:
                    raise ValueError("invalid Twelve Data minute timestamp")
                if cursor <= ts < boundary:
                    bars.append(Bar(timestamp=ts, open=float(v["open"]), high=float(v["high"]),
                                    low=float(v["low"]), close=float(v["close"]),
                                    volume=float(v["volume"])))
            cursor = boundary
        return bars

    def fetch_quote(self, symbol: str, *, as_of: datetime) -> Quote:
        as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        q = self._get("quote", symbol=symbol)
        last = _f(q.get("close"))
        ts = self._parse_dt(q.get("datetime"))
        # NO bid/ask on TD free quote -> leave 0.0 (downstream treats huge spread as
        # invalid and prefers `last`); this is a coarse last-price fallback only.
        return Quote(
            symbol=symbol, bid=0.0, ask=0.0, last=last or 0.0, as_of=as_of, quote_ts=ts,
            day_open=_f(q.get("open")), day_high=_f(q.get("high")), day_low=_f(q.get("low")),
            volume=_f(q.get("volume")), prev_close=_f(q.get("previous_close")))

    @staticmethod
    def _parse_dt(s) -> datetime | None:
        if not s:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(str(s), fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        return None
