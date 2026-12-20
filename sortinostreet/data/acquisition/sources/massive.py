"""Validated Massive minute bars and historical option reference responses."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
import math
import re

import pandas as pd

from sortinostreet.markets.us_equity_hours import equity_bar_bounds, in_equity_pause


BAR_COLUMNS = ["open", "high", "low", "close", "volume", "vwap", "trade_count"]
CONTRACT_COLUMNS = ["occ", "underlying", "strike", "expiry", "type"]
_OCC = re.compile(r"^O:(.+)(\d{6})([CP])(\d{8})$")


def empty_bars() -> pd.DataFrame:
    frame = pd.DataFrame({name: pd.Series(dtype="float64") for name in BAR_COLUMNS})
    frame.index = pd.DatetimeIndex([], tz="UTC", name="timestamp")
    return frame


def empty_contracts() -> pd.DataFrame:
    return pd.DataFrame({name: pd.Series(dtype="float64" if name == "strike" else "str")
                         for name in CONTRACT_COLUMNS})


def market_bounds(start: str, end: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Inclusive New York dates as a half-open interval of UTC instants."""
    lo = pd.Timestamp(start, tz="America/New_York").tz_convert("UTC")
    next_day = date.fromisoformat(end) + timedelta(days=1)
    hi = pd.Timestamp(next_day, tz="America/New_York").tz_convert("UTC")
    return lo, hi


def normalize_bars(rows: list[dict], lo: datetime, hi: datetime) -> pd.DataFrame:
    """Validate the exact half-open request window and preserve source minute labels."""
    if not rows:
        return empty_bars()
    frame = pd.DataFrame(rows)
    required = {"t", "o", "h", "l", "c", "v"}
    if not required.issubset(frame):
        raise ValueError(f"aggregate response missing fields: {sorted(required - set(frame))}")
    stamp = pd.to_numeric(frame["t"], errors="raise")
    if stamp.isna().any() or not (stamp % 60000 == 0).all():
        raise ValueError("minute aggregates must have non-null minute-start epoch milliseconds")
    frame["timestamp"] = pd.to_datetime(stamp, unit="ms", utc=True)
    frame = frame.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close",
                                  "v": "volume", "vw": "vwap", "n": "trade_count"})
    for name in BAR_COLUMNS:
        if name not in frame:
            frame[name] = float("nan")
        frame[name] = pd.to_numeric(frame[name], errors="raise").astype("float64")
    frame = frame.set_index("timestamp")[BAR_COLUMNS].sort_index()
    if ((frame.index < lo) | (frame.index >= hi)).any():
        raise ValueError("aggregate response contains observations outside requested market dates")
    prices = frame[["open", "high", "low", "close"]]
    if not prices.apply(lambda column: column.map(math.isfinite)).all().all() or not (prices > 0).all().all():
        raise ValueError("aggregate prices must be finite and positive")
    if ((frame.low > prices.min(axis=1)) | (frame.high < prices.max(axis=1))).any():
        raise ValueError("aggregate OHLC envelope is invalid")
    if not frame.volume.map(math.isfinite).all() or (frame.volume < 0).any():
        raise ValueError("aggregate volume must be finite and nonnegative")
    for name in ("vwap", "trade_count"):
        valid = frame[name].dropna()
        if not valid.map(math.isfinite).all() or (valid < 0).any():
            raise ValueError(f"aggregate {name} is invalid")
    counts = frame.trade_count.dropna()
    if not (counts % 1 == 0).all():
        raise ValueError("aggregate trade_count must be an integer when supplied")
    return merge_bars([frame])


def merge_bars(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """Deduplicate matching boundary observations; conflicting values fail closed."""
    nonempty = [frame for frame in frames if not frame.empty]
    if not nonempty:
        return empty_bars()
    combined = pd.concat(nonempty).sort_index()
    duplicates = combined[combined.index.duplicated(keep=False)]
    if not duplicates.empty and (duplicates.groupby(level=0).nunique(dropna=False) > 1).any().any():
        raise ValueError("conflicting aggregate observations at the same timestamp")
    return combined[~combined.index.duplicated(keep="first")]


def fetch_bars(client, symbol: str, start: str, end: str) -> pd.DataFrame:
    # Only stocks and ETFs have a consolidated overnight session. Massive
    # accepts inclusive epoch milliseconds for both ends of the request.
    option = symbol.startswith("O:")
    lo, hi = market_bounds(start, end) if option else equity_bar_bounds(start, end)
    start_ms = int(lo.timestamp()) * 1000
    end_ms = int(hi.timestamp()) * 1000 - 1
    path = f"/v2/aggs/ticker/{symbol}/range/1/minute/{start_ms}/{end_ms}"
    rows = list(client.pages(path, {"adjusted": "false", "sort": "asc", "limit": 50000}))
    frame = normalize_bars(rows, lo, hi)
    if not option and start < end and not frame.empty:
        # Match the union of single-day requests even if a provider reports
        # prints in the 20:00–21:00 ET break inside a wider request.
        pause = in_equity_pause(frame.index)
        if pause.any():
            logging.getLogger(__name__).warning("Excluded %d %s bars during the daily pause", pause.sum(), symbol)
            frame = frame.loc[~pause]
    return frame


def normalize_contracts(rows: list[dict], underlying: str,
                        expiry_start: str, expiry_end: str,
                        *, exclude_nonstandard: bool = True) -> tuple[pd.DataFrame, list[dict]]:
    """Validate OCC identity and retain only contracts the broker can represent."""
    accepted, excluded = [], []
    for row in rows:
        occ = row.get("ticker")
        match = _OCC.fullmatch(occ or "")
        if not match:
            raise ValueError("option reference response contains an invalid OCC symbol")
        root, ymd, cp, strike_text = match.groups()
        expiry = date.fromisoformat(f"20{ymd[:2]}-{ymd[2:4]}-{ymd[4:6]}").isoformat()
        strike = int(strike_text) / 1000.0
        option_type = "call" if cp == "C" else "put"
        if row.get("expiration_date") != expiry or row.get("contract_type") != option_type:
            raise ValueError(f"option metadata disagrees with OCC expiry/type: {occ}")
        supplied_strike = row.get("strike_price")
        if supplied_strike is None or not math.isclose(float(supplied_strike), strike, abs_tol=1e-8):
            raise ValueError(f"option metadata disagrees with OCC strike: {occ}")
        if row.get("underlying_ticker", underlying) != underlying:
            raise ValueError(f"option reference has unexpected underlying: {occ}")
        if not expiry_start <= expiry <= expiry_end:
            raise ValueError(f"option reference outside requested expiration range: {occ}")
        reasons = []
        if root != underlying:
            reasons.append("nonstandard_occ_root")
        if row.get("shares_per_contract") != 100:
            reasons.append("missing_or_nonstandard_multiplier")
        if row.get("additional_underlyings"):
            reasons.append("additional_deliverables")
        if reasons:
            detail = {"occ": occ, "reasons": reasons,
                      "shares_per_contract": row.get("shares_per_contract"),
                      "additional_underlyings": row.get("additional_underlyings"),
                      "exercise_style": row.get("exercise_style"), "correction": row.get("correction")}
            if not exclude_nonstandard:
                raise ValueError(f"unsupported option contract {occ}: {', '.join(reasons)}")
            excluded.append(detail)
            continue
        accepted.append({"occ": occ, "underlying": underlying, "strike": strike,
                         "expiry": expiry, "type": option_type})
    if not accepted:
        return empty_contracts(), excluded
    return merge_contracts([pd.DataFrame(accepted, columns=CONTRACT_COLUMNS)]), excluded


def merge_contracts(frames: list[pd.DataFrame]) -> pd.DataFrame:
    nonempty = [frame for frame in frames if not frame.empty]
    if not nonempty:
        return empty_contracts()
    frame = pd.concat(nonempty, ignore_index=True)[CONTRACT_COLUMNS]
    duplicate = frame[frame.occ.duplicated(keep=False)]
    if not duplicate.empty and (duplicate.groupby("occ").nunique(dropna=False) > 1).any().any():
        raise ValueError("conflicting option metadata for the same OCC symbol")
    return frame.drop_duplicates("occ").sort_values(["expiry", "strike", "type", "occ"]).reset_index(drop=True)


def fetch_contracts(client, underlying: str, as_of: str, expiry_start: str, expiry_end: str,
                    *, expired: bool, exclude_nonstandard: bool = True,
                    strike_bounds: tuple[float, float] | None = None):
    params = {"underlying_ticker": underlying, "as_of": as_of,
              "expiration_date.gte": expiry_start, "expiration_date.lte": expiry_end,
              "expired": str(expired).lower(), "limit": 1000}
    if strike_bounds is not None:
        params.update({"strike_price.gte": strike_bounds[0], "strike_price.lte": strike_bounds[1]})
    rows = list(client.pages("/v3/reference/options/contracts", params))
    return normalize_contracts(rows, underlying, expiry_start, expiry_end,
                               exclude_nonstandard=exclude_nonstandard)
