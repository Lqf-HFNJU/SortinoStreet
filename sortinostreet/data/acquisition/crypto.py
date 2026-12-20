"""Optional historical BTC/USD minute observations from Alpaca."""
from __future__ import annotations

from datetime import datetime, timezone

from .errors import AcquisitionError
from .sources.massive import market_bounds, normalize_bars


def collect(ctx):
    if not ctx.settings["macro"]["enabled"] or not ctx.settings["macro"]["btc"]:
        return

    def acquire():
        import pandas as pd
        lo, hi = market_bounds(ctx.start, ctx.end)
        params = {"symbols": "BTC/USD", "timeframe": "1Min", "start": lo.isoformat(),
                  "end": hi.isoformat(), "limit": 10000, "sort": "asc"}
        seen, rows = set(), []
        while True:
            page = ctx.client("alpaca").get("/v1beta3/crypto/us/bars", params)
            if not isinstance(page, dict) or not isinstance(page.get("bars"), dict):
                raise AcquisitionError("alpaca: invalid crypto bars payload")
            values = page["bars"].get("BTC/USD", [])
            if not isinstance(values, list):
                raise AcquisitionError("alpaca: invalid BTC records")
            for row in values:
                stamp = pd.Timestamp(row["t"])
                if stamp.tzinfo is None:
                    raise AcquisitionError("alpaca: BTC timestamp lacks timezone")
                if stamp == hi:
                    continue  # Some APIs treat the exact end timestamp as inclusive.
                rows.append({**row, "t": int(stamp.value // 1_000_000)})
            token = page.get("next_page_token")
            if not token:
                break
            if token in seen:
                raise AcquisitionError("alpaca: repeated BTC pagination token")
            seen.add(token)
            params["page_token"] = token
        frame = normalize_bars(rows, lo, hi)
        if frame.empty:
            raise AcquisitionError("alpaca: configured BTC range has no source observations")
        return [ctx.write_frame("macro/spot_btc.parquet", frame)]

    ctx.run("macro:spot_btc", "alpaca", {"symbol": "BTC/USD", "start": ctx.start, "end": ctx.end}, acquire)
