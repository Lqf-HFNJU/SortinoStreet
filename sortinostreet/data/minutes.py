"""Minute tape validation shared by historical downloads and paper feeds."""
from datetime import datetime

from sortinostreet.core.models import Bar


class InvalidMinuteBars(ValueError):
    """A tape validation error safe to include in a dataset report."""


def validate_minutes(frame):
    """Validate each row before counting minutes."""
    import numpy as np
    import pandas as pd

    index = frame.index
    if (not isinstance(index, pd.DatetimeIndex) or index.tz is None or index.hasnans
            or not index.is_monotonic_increasing or not index.is_unique):
        raise InvalidMinuteBars("bars need a sorted, unique, timezone-aware timestamp index")
    utc = index.tz_convert("UTC")
    if not utc.equals(utc.floor("min")):
        raise InvalidMinuteBars("bars must be labelled at exact minute boundaries")
    columns = ["open", "high", "low", "close", "volume"]
    if not frame.columns.is_unique or any(c not in frame or frame[c].dtype.kind not in "iuf" for c in columns):
        raise InvalidMinuteBars("bars need numeric OHLCV columns")
    values = frame[columns].to_numpy(dtype=float, na_value=np.nan)
    opening, high, low, closing, volume = values.T
    if not np.isfinite(values).all() or (values[:, :4] <= 0).any() or (volume < 0).any():
        raise InvalidMinuteBars("OHLCV must be finite with positive prices and nonnegative volume")
    if (low > np.minimum(opening, closing)).any() or (high < np.maximum(opening, closing)).any():
        raise InvalidMinuteBars("invalid OHLC price envelope")


def minute_frame(rows: list[Bar], start: datetime, end: datetime):
    """Clip and order a vendor response, accepting exact duplicates only."""
    import pandas as pd

    records = [(b.timestamp, b.open, b.high, b.low, b.close, b.volume, b.vwap, b.trade_count)
               for b in rows if start <= b.timestamp < end]
    df = pd.DataFrame.from_records(records, columns=[
        "timestamp", "open", "high", "low", "close", "volume", "vwap", "trade_count"])
    if df.empty:
        return df
    df["timestamp"] = pd.to_datetime(df.timestamp, utc=True).dt.tz_convert(start.tzinfo)
    df = df.drop_duplicates().set_index("timestamp").sort_index()
    validate_minutes(df)
    return df
