"""Read-only, session-scoped evidence for Alpaca paper valuations."""

from __future__ import annotations

import math
import os
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sortinostreet.core.symbols import normalize_symbol
from sortinostreet.data.http import install_read_retries

_ET = ZoneInfo("America/New_York")
_UTC = timezone.utc


def _number(value, *, positive=False) -> float:
    if isinstance(value, bool):
        raise ValueError("invalid account value")
    result = float(value)
    if not math.isfinite(result) or (positive and result <= 0):
        raise ValueError("invalid account value")
    return result


def _instant(value: str) -> datetime:
    at = datetime.fromisoformat(value)
    if at.utcoffset() is None:
        raise ValueError("missing account activity timezone")
    return at.astimezone(_UTC)


def _equity(client, first: datetime, stop: datetime) -> dict[str, float]:
    """Portfolio History labels each end-of-minute equity with the minute's start."""
    if first == stop:
        return {}
    history = client.get("/account/portfolio/history", data={
        "start": first.isoformat(), "end": stop.isoformat(), "timeframe": "1Min",
        "intraday_reporting": "market_hours",
    })
    if history["timeframe"] != "1Min":
        raise ValueError("unexpected portfolio history resolution")
    equity = {}
    for ts, value in zip(history["timestamp"], history["equity"], strict=True):
        if type(ts) is not int or ts % 60:
            raise ValueError("invalid portfolio history minute")
        at = datetime.fromtimestamp(ts, _UTC)
        if first <= at < stop:
            key = at.isoformat()
            if key in equity:
                raise ValueError("duplicate portfolio history minute")
            equity[key] = _number(value, positive=True)
    if len(equity) != (stop - first) // timedelta(minutes=1):
        raise ValueError("incomplete portfolio history")
    return equity


def _activities(client, start: datetime, end: datetime) -> tuple[list, list]:
    # The API's date filter selects creation day. A non-trade row may carry a
    # settlement date only, which does not establish an intraday effective time.
    params = {"date": start.astimezone(_ET).date().isoformat(), "direction": "asc", "page_size": 100}
    seen, fills, activities = set(), [], []
    while True:
        page = client.get("/account/activities", data=dict(params))
        if not isinstance(page, list) or len(page) > params["page_size"]:
            raise ValueError("invalid account activities page")
        for row in page:
            key, kind = row["id"], row["activity_type"]
            if not all(isinstance(x, str) and x.strip() for x in (key, kind)) or key in seen:
                raise ValueError("invalid or duplicate account activity")
            seen.add(key)
            if kind == "FILL":
                if start <= _instant(row["transaction_time"]) < end:
                    fills.append(key)
                continue
            item = {"id": key, "activity_type": kind, "date": date.fromisoformat(row["date"]).isoformat()}
            if row.get("transaction_time"):
                item["transaction_time"] = _instant(row["transaction_time"]).isoformat()
            if row.get("symbol"):
                item["symbol"] = normalize_symbol(row["symbol"])
            for field in ("qty", "net_amount"):
                if row.get(field) is not None:
                    item[field] = _number(row[field])
            activities.append(item)
        if len(page) < params["page_size"]:
            return activities, fills
        params["page_token"] = page[-1]["id"]


def _market_client(option: bool):
    if option:
        from alpaca.data.historical.option import OptionHistoricalDataClient as Client
    else:
        from alpaca.data.historical.stock import StockHistoricalDataClient as Client
    client = Client(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"])
    install_read_retries(client)
    return client


def _marks(client, symbol: str, first: datetime, stop: datetime) -> dict[str, float]:
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.timeframe import TimeFrame

    # Both bars endpoints include the end label. Ask for the local day's
    # earlier trades too, so sparse symbols have a mark before their first fill.
    midnight = first.astimezone(_ET).replace(hour=0, minute=0)
    ticker = symbol.removeprefix("O:")
    params = dict(symbol_or_symbols=ticker, timeframe=TimeFrame.Minute, start=midnight,
                  end=stop - timedelta(seconds=1))
    if symbol.startswith("O:"):
        from alpaca.data.requests import OptionBarsRequest
        response = client.get_option_bars(OptionBarsRequest(**params))
    else:
        from alpaca.data.requests import StockBarsRequest
        request = StockBarsRequest(**params, feed=DataFeed.IEX, adjustment=Adjustment.RAW, asof="-")
        response = client.get_stock_bars(request)
    prices = {}
    for bar in response.data.get(ticker, []):
        ts = bar.timestamp
        at = ts.astimezone(_UTC) if ts.utcoffset() is not None else ts.replace(tzinfo=_UTC)
        if not midnight <= at < stop:
            continue
        if at.second or at.microsecond or at in prices:
            raise ValueError("invalid or duplicate market minute")
        prices[at] = _number(bar.close, positive=True)
    previous = max((at for at in prices if at < first), default=first)
    return {at.isoformat(): prices[at] for at in sorted(prices) if at >= previous}


def load_session(broker, start: datetime, end: datetime, symbols: set[str]) -> dict:
    """Return UTC minute-start keys, all non-trade activities and fill IDs in [start, end).

    Include the complete minute containing the start, never an unfinished final
    minute. A failed symbol request is distinguishable from a valid empty tape.
    """
    if start.utcoffset() is None or end.utcoffset() is None or start >= end:
        raise ValueError("expected a positive timezone-aware valuation interval")
    if start.astimezone(_ET).date() != end.astimezone(_ET).date():
        raise ValueError("expected a single New York trading date")
    first = start.astimezone(_UTC).replace(second=0, microsecond=0)
    stop = end.astimezone(_UTC).replace(second=0, microsecond=0)
    try:
        account = broker.execution_identity()
        equity = _equity(broker._client, first, stop)
    except Exception:
        raise ValueError("Alpaca paper minute equity unavailable or incomplete") from None
    try:
        activities, fills = _activities(broker._client, start, end)
    except Exception:
        raise ValueError("Alpaca paper account activities unavailable or incomplete") from None

    clients, marks, unavailable = {}, {}, []
    for symbol in sorted({normalize_symbol(s) for s in symbols}):
        option = symbol.startswith("O:")
        try:
            if option not in clients:
                clients[option] = _market_client(option)
            marks[symbol] = _marks(clients[option], symbol, first, stop)
        except Exception:
            # Keep other symbols usable. SDK exceptions may include private request details.
            unavailable.append(symbol)
            marks[symbol] = {}
    return {"account_identity": account, "equity": equity, "marks": marks, "activities": activities,
            "fill_ids": fills, "unavailable_symbols": unavailable}
