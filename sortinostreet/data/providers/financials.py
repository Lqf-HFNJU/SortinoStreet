"""Point-in-time statement selection and genuinely consecutive-quarter flows.

`period_end` identifies the economic period; `available_at` is a version's replay
eligibility time. The latter is conservatively bounded by the next market-local
midnight after its filing/acceptance date, not a claim of exact publication time.
"""
from __future__ import annotations

import math

import pandas as pd


FLOW_FIELDS = ("revenue", "net_income", "eps_diluted", "eps_basic", "gross_profit",
               "operating_income", "operating_cash_flow")
STATEMENT_FIELDS = (*FLOW_FIELDS, "assets", "liabilities", "equity")


def number(value):
    """Missing/non-finite statement cells stay missing; zero is a reported value."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _present(value):
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return not bool(pd.isna(value))


def _date(value):
    if not _present(value):
        return None
    try:
        # These are fiscal/filing calendar labels, not instants to tz-convert.
        date = pd.Timestamp(str(value)[:10])
        return None if pd.isna(date) else date.normalize()
    except (TypeError, ValueError):
        return None


def available_at(row, market_tz):
    """UTC eligibility, bounded below by the filing/acceptance day-end policy.

    Profiles pass their observation date as filing_date. Nonempty invalid explicit
    metadata fails closed; missing explicit metadata uses the conservative floor.
    """
    explicit = row.get("available_at")
    ts = None
    if _present(explicit):
        try:
            ts = pd.Timestamp(explicit)
            if ts.tzinfo is None or pd.isna(ts):
                return None
            ts = ts.tz_convert("UTC")
        except (TypeError, ValueError):
            return None
    filed = _date(row.get("filing_date"))
    if filed is None:
        return None
    for field in ("acceptance_datetime", "acceptance_date", "accepted_at"):
        value = row.get(field)
        if _present(value):
            try:
                accepted = pd.Timestamp(value)
                if pd.isna(accepted):
                    return None
                if accepted.tzinfo is not None:
                    accepted = accepted.tz_convert(market_tz).tz_localize(None)
                filed = max(filed, accepted.normalize())
            except (TypeError, ValueError):
                return None
    # Add a CALENDAR day before localizing, so DST transitions do not shift midnight.
    floor = (filed + pd.DateOffset(days=1)).tz_localize(market_tz).tz_convert("UTC")
    return max(floor, ts) if ts is not None else floor


def _year(value):
    n = number(value)
    return int(n) if n is not None and n.is_integer() else None


def _ttm_only(value):
    return _present(value) and str(value).strip().lower() in {"true", "1", "1.0"}


def _accepted_utc(row):
    times = []
    for field in ("acceptance_datetime", "acceptance_date", "accepted_at"):
        value = row.get(field)
        if _present(value):
            try:
                timestamp = pd.Timestamp(value)
                if not pd.isna(timestamp) and timestamp.tzinfo is not None:
                    times.append(timestamp.tz_convert("UTC"))
            except (TypeError, ValueError):
                pass
    return max(times) if times else None


def _fiscal_period(row):
    fp = str(row.get("fiscal_period", "")).upper().strip()
    if fp not in {"Q1", "Q2", "Q3", "Q4", "FY"}:
        return None
    # Some vendor rows label a rolling twelve-month result with a fiscal quarter
    # or FY. A known TTM/YTD row is not a standalone quarter or an annual filing.
    for key in ("timeframe", "period_type", "duration_type"):
        label = str(row.get(key, "")).strip().lower()
        if label in {"ttm", "ltm", "trailing", "trailing_twelve_months", "ytd"}:
            return None
        if label == "annual" and fp != "FY":
            return None
    start, end = _date(row.get("start_date")), _date(row.get("period_end"))
    if start is not None and end is not None:
        days = (end - start).days + 1
        if not (330 <= days <= 380 if fp == "FY" else 65 <= days <= 110):
            return None
    return fp


class FinancialHistory:
    """An immutable as-of view. Revisions never change periods before publication."""

    def __init__(self, frame, cut, market_tz, splits=None):
        self.rows = []
        self.quarters = []
        self._splits = []
        if frame is None or frame.empty:
            return
        instant = pd.Timestamp(cut)
        if instant.tzinfo is None:
            instant = instant.tz_localize(market_tz)
        instant = instant.tz_convert("UTC")
        local_day = instant.tz_convert(market_tz).tz_localize(None).normalize()
        if splits is not None and not splits.empty:
            for split in splits.to_dict("records"):
                effective = _date(split.get("execution_date"))
                if effective is not None and effective <= local_day:
                    before, after = number(split.get("split_from")), number(split.get("split_to"))
                    factor = (before / after if before is not None and after is not None
                              and before > 0 and after > 0 else None)
                    self._splits.append((effective, factor))
        for position, record in enumerate(frame.to_dict("records")):
            release = available_at(record, market_tz)
            end = _date(record.get("period_end"))
            fp = _fiscal_period(record)
            auxiliary = _ttm_only(record.get("ttm_only"))
            if release is None or release > instant or end is None or end > local_day or fp is None:
                continue
            if auxiliary and fp != "Q4":
                continue
            self.rows.append({**record, "_end": end, "_available": release, "_fp": fp,
                              "_year": _year(record.get("fiscal_year")), "_cik": _year(record.get("cik")),
                              "_position": position, "_ttm_only": auxiliary})
        self.rows.sort(key=lambda r: (r["_end"], *self._version_key(r)))
        # Select versions AFTER the public-time filter. A later amendment of an
        # older period can update TTM without replacing the latest period report.
        latest = {}
        for row in self.rows:
            # FY and a proven standalone Q4 are DIFFERENT durations with the same
            # period end. Keep both; a global end-only dedupe would discard one.
            latest.setdefault(row["_end"], {})[row["_fp"]] = row
        for end, periods in sorted(latest.items()):
            row = periods.get("Q4") or max(periods.values(), key=self._version_key)
            annual = periods.get("FY")
            quarter = {"end": end, "quarter": 4 if row["_fp"] == "FY" else int(row["_fp"][1]),
                       "year": row["_year"], "cik": row["_cik"],
                       "values": {f: self._flow(row, f) for f in FLOW_FIELDS}}
            if row["_fp"] == "FY":
                quarter["values"] = self._annual_q4(row)
            elif row["_fp"] == "Q4" and annual is not None:
                compatible = all(row[key] is None or annual[key] is None or row[key] == annual[key]
                                 for key in ("_year", "_cik"))
                if compatible:
                    fallback = self._annual_q4(annual)
                    if row["_ttm_only"] and self._annual_supersedes_auxiliary(annual, row):
                        # A Q4 derived from an older annual version is not an
                        # independent observation. A newer FY can invalidate it;
                        # recompute every field, leaving unprovable fields missing.
                        quarter["values"] = fallback
                    else:
                        quarter["values"] = {field: value if value is not None else fallback[field]
                                             for field, value in quarter["values"].items()}
                    for key in ("year", "cik"):
                        if quarter[key] is None:
                            quarter[key] = annual["_" + key]
            # Keep missing periods/values in the series: dropping them and taking
            # the last four surviving numbers would silently bridge missing quarters.
            self.quarters.append(quarter)

    @staticmethod
    def _version_key(row):
        accepted = _accepted_utc(row)
        return (row["_available"], accepted if accepted is not None else pd.Timestamp.min.tz_localize("UTC"),
                row["_position"])

    @staticmethod
    def _annual_supersedes_auxiliary(annual, auxiliary):
        if annual["_available"] != auxiliary["_available"]:
            return annual["_available"] > auxiliary["_available"]
        annual_accession, auxiliary_accession = annual.get("sec_accession"), auxiliary.get("sec_accession")
        if _present(annual_accession) and _present(auxiliary_accession):
            if str(annual_accession) == str(auxiliary_accession):
                return False
            # Different source versions can share the same conservative midnight
            # gate. Order by their actual accepted instants where both are known;
            # otherwise an old derived amount has no proven link to this FY.
            annual_time, auxiliary_time = _accepted_utc(annual), _accepted_utc(auxiliary)
            return annual_time is None or auxiliary_time is None or annual_time >= auxiliary_time
        return False

    def _annual_q4(self, row):
        """Per-field Q4 fallback, only from this annual filing's own Q1-Q3."""
        prior = self.quarters[-3:]
        quarter = {"end": row["_end"], "quarter": 4, "year": row["_year"], "cik": row["_cik"]}
        same_year = (len(prior) == 3 and [q["quarter"] for q in prior] == [1, 2, 3]
                     and self._consecutive([*prior, quarter]))
        start = _date(row.get("start_date"))
        if start is not None and prior:
            same_year = same_year and 65 <= (prior[0]["end"] - start).days + 1 <= 110
        return {
            field: (self._flow(row, field) - sum(q["values"][field] for q in prior)
                    if same_year and self._flow(row, field) is not None
                    and all(q["values"][field] is not None for q in prior) else None)
            for field in FLOW_FIELDS
        }

    def _flow(self, row, field):
        value = number(row.get(field))
        if value is None or field not in {"eps_diluted", "eps_basic"} or not self._splits:
            return value
        filed = _date(row.get("filing_date"))
        if filed is None:
            return None
        # Each *version* is on the share basis of its filing date. Normalize only
        # derived EPS to splits already effective by the replay cursor. A later
        # restatement filed after a split must not be divided a second time.
        for effective, factor in self._splits:
            if effective > filed:
                if factor is None:
                    return None
                value *= factor
        return value

    @staticmethod
    def _consecutive(quarters):
        if len({q["cik"] for q in quarters if q["cik"] is not None}) > 1:
            return False
        for previous, current in zip(quarters, quarters[1:]):
            if current["quarter"] != previous["quarter"] % 4 + 1:
                return False
            if not 65 <= (current["end"] - previous["end"]).days <= 110:
                return False
            if previous["year"] is not None and current["year"] is not None:
                expected = previous["year"] + (current["quarter"] == 1)
                if current["year"] != expected:
                    return False
        # Where only some quarter rows have fiscal_year, they must still agree
        # with the relative quarter sequence (no FY-2026 minus FY-2025 quarters).
        anchor = next((i for i, q in enumerate(quarters) if q["year"] is not None), None)
        if anchor is not None:
            base = quarters[anchor]["year"] * 4 + quarters[anchor]["quarter"] - anchor
            if any(q["year"] is not None and q["year"] * 4 + q["quarter"] != base + i
                   for i, q in enumerate(quarters)):
                return False
        return True

    @property
    def latest(self):
        return next((row for row in reversed(self.rows) if not row["_ttm_only"]), None)

    def annual(self, field):
        """Latest actually annual filing; quarterly and explicitly TTM rows are excluded."""
        if not self.latest:
            return None
        rows = [r for r in self.rows if r["_fp"] == "FY" and not r["_ttm_only"]
                and 0 <= (self.latest["_end"] - r["_end"]).days <= 380
                and not (self.latest["_cik"] is not None and r["_cik"] is not None
                         and self.latest["_cik"] != r["_cik"])]
        return self._flow(rows[-1], field) if rows else None

    def ttm_sum(self, field, *, quarters_ago=0):
        count = 4 + quarters_ago
        if len(self.quarters) < count:
            return None
        # For YoY, all eight quarters must be consecutive, not two disconnected
        # blocks of four that just happen to be the last available observations.
        history = self.quarters[-count:]
        if not self._consecutive(history):
            return None
        window = history[:4]
        values = [q["values"].get(field) for q in window]
        if any(value is None for value in values):
            return None
        return round(sum(values), 4)

    def financials(self):
        row = self.latest
        if row is None:
            return None
        out = {"period_end": row["_end"].date().isoformat(),
               "filing_date": str(row.get("filing_date", ""))[:10],
               "fiscal_period": row["_fp"],
               "period_covers": "full fiscal year" if row["_fp"] == "FY" else "this fiscal quarter only",
               **{field: number(row.get(field)) for field in STATEMENT_FIELDS}}
        # Expose the summary TTM fields here; other flow histories feed valuation.
        ttm = {field: self.ttm_sum(field) for field in ("revenue", "net_income", "eps_diluted")}
        if any(value is not None for value in ttm.values()):
            out["ttm"] = {**ttm, "note": "trailing four consecutive fiscal quarters; "
                          "FY-derived Q4 requires the same fiscal year's Q1-Q3"}
        return out
