"""FRED/ALFRED observations with their historical release and revision intervals."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import math
from zoneinfo import ZoneInfo

import pandas as pd

from sortinostreet.data.acquisition.financials import available_after_day


def vintage_today():
    """Freeze the vintage cutoff in FRED's St. Louis local date, including DST."""
    return datetime.now(ZoneInfo("America/Chicago")).date().isoformat()


def _realtime_windows(start, end):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first > last:
        raise ValueError("FRED observation start is after the vintage cutoff")
    while True:
        # JSON permits at most 2,000 distinct vintage dates, independently of
        # observation pagination. At most 2,000 calendar dates fit this bound.
        stop = min(last, first + timedelta(days=1999))
        yield first.isoformat(), stop.isoformat()
        if stop == last:
            return
        # The shared date identifies intervals clipped at the window boundary.
        first = stop


def fetch_series(client, series_id: str, start: str, end: str, *, vintage_end: str | None = None):
    """Fetch the starting snapshot and all subsequent real-time revisions."""
    vintage_end = vintage_end or vintage_today()
    observations, windows = {}, []
    pages = response_count = 0
    for lower, upper in _realtime_windows(start, vintage_end):
        params = {"series_id": series_id, "file_type": "json", "observation_start": start,
                  "observation_end": end, "realtime_start": lower, "realtime_end": upper,
                  "output_type": 1, "limit": 100000, "offset": 0, "sort_order": "asc"}
        items, total = [], None
        while True:
            payload = client.get("/fred/series/observations", params=params)
            if not isinstance(payload, dict) or "observations" not in payload:
                raise ValueError("FRED response is missing observations")
            if payload.get("error_code") or payload.get("error_message"):
                raise ValueError("FRED returned an API error")
            for field, expected in (("realtime_start", lower), ("realtime_end", upper)):
                if field in payload and payload[field] != expected:
                    raise ValueError("FRED response real-time range differs from the request")
            count, offset = payload.get("count"), payload.get("offset")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("FRED response has no valid total count")
            if offset != params["offset"] or (total is not None and count != total):
                raise ValueError("FRED pagination total or offset changed")
            total = count
            page = payload["observations"]
            if not isinstance(page, list) or len(items) + len(page) > total:
                raise ValueError("FRED pagination returned inconsistent row counts")
            if not page and len(items) < total:
                raise ValueError("FRED pagination ended before the advertised count")
            items.extend(page)
            pages += 1
            if len(items) == total:
                break
            params = {**params, "offset": len(items)}
        response_count += total
        windows.append({"realtime_start": lower, "realtime_end": upper, "response_count": total})
        boundary = ({day: revisions[-1]["value"] for day, revisions in observations.items()
                     if revisions[-1]["realtime_end"] == lower} if len(windows) > 1 else None)
        boundary_seen = set()
        seen = set()
        for item in sorted(items, key=lambda row: (row["date"], row["realtime_start"])):
            day = date.fromisoformat(item["date"])
            first, last = date.fromisoformat(item["realtime_start"]), date.fromisoformat(item["realtime_end"])
            if not date.fromisoformat(start) <= day <= date.fromisoformat(end) or first > last:
                raise ValueError("FRED observation or real-time interval is outside the requested range")
            if first.isoformat() > upper or last.isoformat() < lower:
                raise ValueError("FRED release is outside the requested vintage range")
            identity = (item["date"], item["realtime_start"])
            if identity in seen:
                raise ValueError("FRED duplicate observation/release identity")
            seen.add(identity)
            value = None if item.get("value") in {".", "", None} else float(item["value"])
            if value is not None and not math.isfinite(value):
                raise ValueError("FRED observation is not finite")
            segment = {"date": day.isoformat(), "value": value,
                       "realtime_start": max(first.isoformat(), lower),
                       "realtime_end": min(last.isoformat(), upper),
                       "source_intervals": 1}
            if boundary is not None and segment["realtime_start"] == lower:
                if day.isoformat() not in boundary or boundary[day.isoformat()] != value:
                    raise ValueError("FRED overlapping real-time intervals are inconsistent")
                boundary_seen.add(day.isoformat())
            previous = observations.setdefault(day.isoformat(), [])
            if previous and segment["realtime_start"] <= previous[-1]["realtime_end"]:
                prior = previous[-1]
                if segment["realtime_start"] != lower or prior["realtime_end"] != lower or prior["value"] != value:
                    raise ValueError("FRED overlapping real-time intervals are inconsistent")
                prior["realtime_end"] = segment["realtime_end"]
                prior["source_intervals"] += 1
            else:
                previous.append(segment)
        if boundary is not None and set(boundary) != boundary_seen:
            raise ValueError("FRED observation disappeared at a shared real-time boundary")
    rows, missing, merged = [], [], []
    for item in (item for series in observations.values() for item in series):
        day = date.fromisoformat(item["date"])
        first, last = date.fromisoformat(item["realtime_start"]), date.fromisoformat(item["realtime_end"])
        value = item["value"]
        if item["source_intervals"] > 1:
            merged.append({key: item[key] for key in ("date", "realtime_start", "realtime_end", "source_intervals")})
        if value is None:
            missing.append({"date": item["date"], "realtime_start": item["realtime_start"]})
            # Retain a missing revision as a tombstone. Dropping it would let an
            # older numerical revision remain visible after its withdrawal.
        rows.append({"date": pd.Timestamp(day), "value": value, "realtime_start": first.isoformat(),
                     "realtime_end": last.isoformat(), "available_at": available_after_day(first.isoformat()),
                     "series_id": series_id, "source": "FRED_ALFRED_realtime_history"})
    frame = pd.DataFrame(rows, columns=["date", "value", "realtime_start", "realtime_end", "available_at",
                                       "series_id", "source"])
    frame["date"] = pd.to_datetime(frame["date"])
    frame = frame.set_index("date").sort_values(["date", "available_at"])
    return frame, {"series_id": series_id, "response_count": response_count,
                   "valid_rows": int(frame["value"].notna().sum()),
                   "pages": pages, "missing_values": missing,
                   "realtime_start": start, "realtime_end": vintage_end, "realtime_windows": windows,
                   "merged_intervals": merged,
                   "vintage_cutoff_timezone": "America/Chicago",
                   "baseline_policy": "Snapshot known at observation_start; its interval start may be clipped, not the original release date.",
                   "availability_policy": "midnight_ET_after_FRED_realtime_start_date",
                   "limits": "FRED vintage dates are day-level evidence, not exact intraday publication times."}
