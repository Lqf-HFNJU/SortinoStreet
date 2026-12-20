"""Normalize SEC facts by filing, fiscal period and unit without backdating values."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from itertools import chain, groupby
import json
import math
import re
from zoneinfo import ZoneInfo

import pandas as pd


ET = ZoneInfo("America/New_York")
FIELDS = {
    "revenue": ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
                "RevenueFromContractWithCustomerIncludingAssessedTax"),
    "net_income": ("ProfitLoss", "NetIncomeLoss"),
    "eps_diluted": ("EarningsPerShareDiluted",),
    "eps_basic": ("EarningsPerShareBasic",),
    "gross_profit": ("GrossProfit",),
    "operating_income": ("OperatingIncomeLoss",),
    "operating_cash_flow": ("NetCashProvidedByUsedInOperatingActivities",),
    "assets": ("Assets",),
    "liabilities": ("Liabilities",),
    "equity": ("StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
               "StockholdersEquity"),
    "current_assets": ("AssetsCurrent",),
    "current_liabilities": ("LiabilitiesCurrent",),
}
BALANCE_FIELDS = {"assets", "liabilities", "equity", "current_assets", "current_liabilities"}
NONNEGATIVE_FIELDS = {"assets", "liabilities", "current_assets", "current_liabilities"}
FORMS = {"10-K", "10-K/A", "10-Q", "10-Q/A"}
NOT_REPORTED = "not directly reported in supported standard concepts and duration"
IDENTITY_COLUMNS = ["filing_date", "acceptance_datetime", "available_at", "period_end", "start_date",
                    "fiscal_period", "fiscal_year", "timeframe", "cik", "sec_accession", "source",
                    "source_filing_url", "source_filing_file_url",
                    "availability_policy", "field_provenance", "field_review_issues"]


def available_after_day(day: str, accepted: str | None = None) -> str:
    """Date-level evidence becomes visible after that New York calendar day."""
    label = date.fromisoformat(str(day))
    if accepted:
        instant = datetime.fromisoformat(str(accepted).replace("Z", "+00:00"))
        if instant.tzinfo is None:
            raise ValueError("acceptance timestamp requires an explicit timezone")
        label = max(label, instant.astimezone(ET).date())
    return datetime.combine(label + timedelta(days=1), time(), ET).astimezone(timezone.utc).isoformat()


def empty_financials() -> pd.DataFrame:
    frame = pd.DataFrame(columns=IDENTITY_COLUMNS + list(FIELDS))
    frame["filing_date"] = pd.to_datetime(frame["filing_date"])
    return frame


def _date(value):
    return date.fromisoformat(str(value))


def _facts_for_filing(facts, accession):
    for field, concepts in FIELDS.items():
        for concept in concepts:
            for unit, rows in facts.get(concept, {}).get("units", {}).items():
                for fact in rows:
                    if fact.get("accn") == accession:
                        yield field, concept, unit, fact


def _period(filing, items):
    end = _date(filing["reportDate"])
    annual = filing["form"].startswith("10-K")
    current = []
    for field, concept, unit, fact in items:
        if field in BALANCE_FIELDS or fact.get("end") != end.isoformat() or not fact.get("start"):
            continue
        days = (end - _date(fact["start"])).days + 1
        if (330 <= days <= 380) if annual else (65 <= days <= 110):
            current.append(fact)
    if not current:
        raise ValueError("no directly reported full-year or standalone-quarter duration")
    starts = {x["start"] for x in current}
    labels = {(str(x.get("fy")), x.get("fp")) for x in current}
    if len(starts) != 1 or len(labels) != 1:
        raise ValueError("conflicting fiscal labels or statement durations")
    year, fp = labels.pop()
    if not year.isdigit() or not 1900 <= int(year) <= 3000:
        raise ValueError("missing fiscal year")
    if fp not in ({"FY"} if annual else {"Q1", "Q2", "Q3", "Q4"}):
        raise ValueError("fiscal period does not match filing form")
    return {"start_date": starts.pop(), "period_end": end.isoformat(),
            "fiscal_period": fp, "fiscal_year": year, "timeframe": "annual" if annual else "quarterly"}


def _validate_period(period):
    start, end = _date(period["start_date"]), _date(period["period_end"])
    fp = period["fiscal_period"]
    duration = (end - start).days + 1
    if fp == "FY":
        if not 330 <= duration <= 380:
            raise ValueError("reviewed annual period is not a complete fiscal year")
    elif fp in {"Q1", "Q2", "Q3", "Q4"}:
        if not 65 <= duration <= 110:
            raise ValueError("reviewed quarter is not a standalone fiscal quarter")
    else:
        raise ValueError("unknown reviewed fiscal period")
    year = str(period["fiscal_year"])
    if not year.isdigit() or not 1900 <= int(year) <= 3000:
        raise ValueError("invalid reviewed fiscal year")
    return {"start_date": start.isoformat(), "period_end": end.isoformat(), "fiscal_period": fp,
            "fiscal_year": year, "timeframe": "annual" if fp == "FY" else "quarterly"}


def _normalize_row(cik, filing, items, period, *, comparative=False, allow_eps=False):
    accession = filing["accessionNumber"]
    if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession):
        raise ValueError("invalid SEC accession")
    filed = _date(filing["filingDate"])
    if filed < _date(period["period_end"]):
        raise ValueError("filing precedes period end")
    accepted = filing.get("acceptanceDateTime") or None
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
    row = {**period, "filing_date": filed.isoformat(), "acceptance_datetime": accepted,
           "available_at": available_after_day(filed.isoformat(), accepted), "cik": str(cik).zfill(10),
           "sec_accession": accession, "source": "sec_companyfacts",
           "source_filing_url": base + accession + "-index.html",
           "source_filing_file_url": base + filing["primaryDocument"] if filing.get("primaryDocument") else None,
           "availability_policy": "after_formal_filing_day_et"}
    provenance, issues = {}, {}
    for field in FIELDS:
        expected = "USD/shares" if field.startswith("eps_") else "USD"
        candidates = [(concept, unit, fact) for f, concept, unit, fact in items if f == field
                      and fact.get("end") == period["period_end"]
                      and (not fact.get("start") if field in BALANCE_FIELDS
                           else fact.get("start") == period["start_date"])]
        eligible = []
        rejected = []
        for concept, unit, fact in candidates:
            value = fact.get("val")
            if unit != expected:
                rejected.append("unexpected_unit")
            elif fact.get("filed") != filed.isoformat():
                rejected.append("fact_and_submission_filing_date_mismatch")
            elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                rejected.append("nonfinite_or_nonnumeric")
            elif field in NONNEGATIVE_FIELDS and value < 0:
                rejected.append("negative_balance")
            else:
                eligible.append({"concept": concept, "unit": unit, "fact": fact})
        # Prefer consolidated figures when a filing also reports the parent's share.
        if field in {"net_income", "equity"}:
            consolidated = [x for x in eligible if x["concept"] == FIELDS[field][0]]
            eligible = consolidated or eligible
        elif field == "revenue":
            # Some issuers only publish the tax-inclusive figure. Use it only
            # in the absence of the standard revenue measures.
            primary = [x for x in eligible if x["concept"] != FIELDS[field][-1]]
            eligible = primary or eligible
        values = {float(x["fact"]["val"]) for x in eligible}
        if comparative and field.startswith("eps_") and not allow_eps:
            row[field] = None
            if candidates:
                issues[field] = "comparative share basis not explicitly reviewed"
        elif len(values) == 1:
            row[field] = values.pop()
            provenance[field] = {"method": "exact_accession_unit_period", "facts": eligible}
        else:
            row[field] = None
            if len(values) > 1:
                issues[field] = "conflicting values for exact filing and period"
            elif rejected:
                issues[field] = sorted(set(rejected))
            else:
                issues[field] = NOT_REPORTED
        if rejected and field not in issues:
            issues[field] = {"excluded_candidates": sorted(set(rejected))}
    row["field_provenance"] = provenance
    row["field_review_issues"] = issues
    return row


def _cumulative_cash_flow(statement, items_by_accession):
    quarter = int(statement["fiscal_period"][1])
    values = {}
    for key, _, unit, fact in items_by_accession[statement["sec_accession"]]:
        if (key != "operating_cash_flow" or unit != "USD" or fact.get("filed") != statement["filing_date"]
                or fact.get("end") != statement["period_end"] or not fact.get("start")):
            continue
        value = fact.get("val")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            continue
        days = (_date(fact["end"]) - _date(fact["start"])).days + 1
        if 65 * quarter <= days <= 110 * quarter:
            values[fact["start"], value] = fact
    return next(iter(values.values())) if len(values) == 1 else None


def _cash_flow_delta(row, prior, items_by_accession, *, fiscal_start=None):
    """Subtract the immediately preceding filing's YTD total on the same fiscal basis."""
    field = "operating_cash_flow"
    if row["field_review_issues"].get(field) != NOT_REPORTED or row["fiscal_year"] != prior["fiscal_year"]:
        return
    current = _cumulative_cash_flow(row, items_by_accession)
    previous = _cumulative_cash_flow(prior, items_by_accession)
    if not current or not previous or current["start"] != previous["start"]:
        return
    if fiscal_start and current["start"] != fiscal_start:
        return
    days_before_prior = (_date(prior["start_date"]) - _date(previous["start"])).days
    preceding = int(prior["fiscal_period"][1]) - 1
    if not 65 * preceding <= days_before_prior <= 110 * preceding:
        return
    row[field] = float(current["val"] - previous["val"])
    row["field_provenance"][field] = {
        "method": "current_ytd_minus_prior_ytd", "concept": FIELDS[field][0], "unit": "USD",
        "current_ytd": current, "prior_ytd": previous, "prior_available_at": prior["available_at"]}
    del row["field_review_issues"][field]


def _cash_flow_q4(annual, visible, items_by_accession):
    """An issuer can report nine months of cash flow without three individual quarters."""
    quarters = {r["fiscal_period"]: r for r in visible
                if r["fiscal_year"] == annual["fiscal_year"] and not r.get("ttm_only")}
    if "Q4" in quarters or "Q3" not in quarters or annual["operating_cash_flow"] is None:
        return None
    if all(quarters.get(q, {}).get("operating_cash_flow") is not None for q in ("Q1", "Q2", "Q3")):
        return None  # FinancialHistory already derives Q4 from these three quarters.
    q3 = quarters["Q3"]
    start = _date(q3["period_end"]) + timedelta(days=1)
    if not 65 <= (_date(annual["period_end"]) - start).days + 1 <= 110:
        return None
    # Keep the FY as the latest published statement. Only this single cash
    # flow enters the TTM calculation. EPS cannot be subtracted on this basis.
    row = {**annual, **dict.fromkeys(FIELDS), "start_date": start.isoformat(), "timeframe": "quarterly",
           "fiscal_period": "Q4", "ttm_only": True, "field_provenance": {},
           "field_review_issues": {"operating_cash_flow": NOT_REPORTED}}
    _cash_flow_delta(row, q3, items_by_accession, fiscal_start=annual["start_date"])
    return row if row["operating_cash_flow"] is not None else None


def _comparative_quarter(row, visible, filing, items):
    """Recover a missing non-EPS quarter only inside a previously disclosed fiscal year."""
    fp = row["fiscal_period"]
    year = str(int(row["fiscal_year"]) - 1)
    history = {r["fiscal_period"]: r for r in visible if r["fiscal_year"] == year}
    annual = history.get("FY")
    if not annual or fp in history or annual["period_end"] >= row["start_date"]:
        return None
    # A fiscal-year boundary plus all earlier adjoining quarters identifies
    # the next missing quarter. The new filing must report a matching period.
    start = _date(annual["start_date"])
    anchors = []
    for q in range(1, int(fp[1])):
        previous = history.get(f"Q{q}")
        if not previous or _date(previous["start_date"]) != start:
            return None
        anchors.append(previous["sec_accession"])
        start = _date(previous["period_end"]) + timedelta(days=1)
    if not 350 <= (_date(row["start_date"]) - start).days <= 380:
        return None
    ends = set()
    for key, _, unit, fact in items:
        if key in BALANCE_FIELDS or unit != "USD" or fact.get("start") != start.isoformat():
            continue
        try:
            end = _date(fact.get("end"))
        except ValueError:
            continue
        if (end < _date(annual["period_end"]) and 65 <= (end - start).days + 1 <= 110
                and 350 <= (_date(row["period_end"]) - end).days <= 380):
            ends.add(end.isoformat())
    if len(ends) != 1:
        return None
    period = {"fiscal_period": fp, "fiscal_year": year, "start_date": start.isoformat(),
              "period_end": ends.pop(), "timeframe": "quarterly"}
    comparative = _normalize_row(row["cik"], filing, items, period, comparative=True)
    if not any(comparative[key] is not None for key in ("revenue", "net_income", "operating_income")):
        return None
    comparative["field_provenance"]["fiscal_period"] = {
        "method": "comparative_within_reported_fy", "annual_accession": annual["sec_accession"],
        "preceding_quarter_accessions": anchors}
    return comparative


def _disclosed_quarters(rows, visible, filings, items_by_accession):
    """Same-day releases cannot supply prior-day evidence to one another."""
    disclosed = []
    reported_q4 = {(r["sec_accession"], r["period_end"]) for r in rows if r["fiscal_period"] == "Q4"}
    for row in rows:
        filing = filings[row["sec_accession"]]
        fp = row["fiscal_period"]
        if row["period_end"] != filing.get("reportDate"):
            disclosed.append(row)
            continue  # Honor reviewed period declarations as supplied.
        if fp == "FY" and (row["sec_accession"], row["period_end"]) not in reported_q4:
            q4 = _cash_flow_q4(row, visible, items_by_accession)
            if q4:
                disclosed.append(q4)
        elif fp in {"Q1", "Q2", "Q3"}:
            previous_end = (_date(row["start_date"]) - timedelta(days=1)).isoformat()
            previous_fp = {"Q1": "FY", "Q2": "Q1", "Q3": "Q2"}[fp]
            prior = next((r for r in reversed(visible) if r["fiscal_period"] == previous_fp
                          and r["period_end"] == previous_end), None)
            if prior and fp == "Q1" and row["fiscal_year"] == prior["fiscal_year"]:
                row["field_provenance"]["fiscal_year"] = {
                    "method": "q1_immediately_after_fy", "reported_year": row["fiscal_year"],
                    "annual_accession": prior["sec_accession"]}
                row["fiscal_year"] = str(int(prior["fiscal_year"]) + 1)
            if prior and fp in {"Q2", "Q3"}:
                _cash_flow_delta(row, prior, items_by_accession)
            comparative = _comparative_quarter(row, visible, filing, items_by_accession[row["sec_accession"]])
            if comparative and not any(r["period_end"] == comparative["period_end"]
                                       for r in chain(visible, disclosed)):
                disclosed.append(comparative)
        disclosed.append(row)
    return disclosed


def _invalidate_revised_cash_flows(latest, available_at, items_by_accession):
    """An amended YTD can invalidate the next quarter without restating its other fields."""
    field = "operating_cash_flow"
    revisions = []
    for key, row in latest.items():
        proof = row["field_provenance"].get(field, {})
        if proof.get("method") != "current_ytd_minus_prior_ytd":
            continue
        previous = proof["prior_ytd"]
        prior = latest[previous["end"], f"Q{int(row['fiscal_period'][1]) - 1}"]
        if prior["sec_accession"] == previous["accn"]:
            continue
        revised = _cumulative_cash_flow(prior, items_by_accession)
        if (revised and prior["fiscal_year"] == row["fiscal_year"]
                and revised["start"] == previous["start"] and revised["val"] == previous["val"]):
            continue
        # Preserve the original filing and share basis. Only a new version becomes
        # visible at the amendment gate, with no unsupported standalone amount.
        if row["available_at"] != available_at:
            row = {**row, "available_at": available_at, "availability_policy": "prior_ytd_revision",
                   "field_provenance": row["field_provenance"].copy(),
                   "field_review_issues": row["field_review_issues"].copy()}
            latest[key] = row
            revisions.append(row)
        row[field] = None
        del row["field_provenance"][field]
        row["field_review_issues"][field] = {
            "reason": "prior YTD no longer verified on the original basis",
            "prior_accession": previous["accn"], "revised_accession": prior["sec_accession"]}
    return revisions


def _complete_quarters(rows, filings, items_by_accession):
    """Resolve fiscal boundaries and dependencies strictly in disclosure order."""
    def order(row):
        accepted = row["acceptance_datetime"]
        instant = datetime.fromisoformat(accepted.replace("Z", "+00:00")) if accepted else None
        return row["available_at"], row["period_end"], instant.timestamp() if instant else -1

    history, latest = [], {}
    for gate, group in groupby(sorted(rows, key=order), key=lambda r: r["available_at"]):
        disclosed = _disclosed_quarters(list(group), history, filings, items_by_accession)
        history.extend(disclosed)
        for row in disclosed:
            latest[row["period_end"], row["fiscal_period"]] = row
        history.extend(_invalidate_revised_cash_flows(latest, gate, items_by_accession))
    for row in history:
        for key in ("field_provenance", "field_review_issues"):
            row[key] = json.dumps(row[key], sort_keys=True, separators=(",", ":"))
    return history


def normalize_companyfacts(payload: dict, filings: list[dict], *, start: str, end: str,
                           reviewed_periods: list[dict] | None = None):
    """Return a reader-compatible frame and an explicit ingestion audit.

    Use the filing's reportDate for current statements. Keep comparative
    observations gated by their actual disclosure and require fiscal boundary
    evidence or an explicit reviewed period declaration.
    """
    cik = str(payload.get("cik", ""))
    if not cik.isdigit():
        raise ValueError("companyfacts response has no numeric CIK")
    facts = payload.get("facts", {}).get("us-gaap", {})
    if not isinstance(facts, dict) or not facts:
        raise ValueError("companyfacts has no supported US-GAAP entity facts")
    # Company Facts is a JSON document. Reject nonstandard NaN and infinity
    # even if the affected concept would be ignored by the selected mapping.
    json.dumps(payload, allow_nan=False)
    by_accession = {}
    for filing in filings:
        if filing.get("form") not in FORMS:
            continue
        accession = filing.get("accessionNumber")
        if accession in by_accession and by_accession[accession] != filing:
            raise ValueError("conflicting submissions for one accession")
        by_accession[accession] = filing
    supplements = {}
    for period in reviewed_periods or []:
        accession = period["sec_accession"]
        if accession not in by_accession:
            raise ValueError("reviewed period references an unavailable filing accession")
        supplements.setdefault(accession, []).append(period)
    rows, quarantined, items_by_accession = [], [], {}
    supported = 0
    for accession, filing in sorted(by_accession.items()):
        filed = _date(filing["filingDate"])
        if not _date(start) <= filed <= _date(end):
            continue
        supported += 1
        items = list(_facts_for_filing(facts, accession))
        items_by_accession[accession] = items
        periods = []
        try:
            periods.append((_period(filing, items), False, True))
        except (KeyError, ValueError, TypeError) as exc:
            quarantined.append({"sec_accession": accession, "reason": str(exc)})
        for item in supplements.get(accession, []):
            periods.append((_validate_period(item), True, item.get("allow_eps") is True))
        seen = set()
        for period, reviewed, allow_eps in periods:
            identity = (period["start_date"], period["period_end"], period["fiscal_period"])
            if identity in seen:
                raise ValueError("duplicate reviewed or current period for one accession")
            seen.add(identity)
            try:
                normalized = _normalize_row(cik, filing, items, period,
                                            comparative=reviewed, allow_eps=allow_eps)
            except (KeyError, ValueError, TypeError) as exc:
                quarantined.append({"sec_accession": accession, "period": period, "reason": str(exc)})
                continue
            if not any(normalized[field] is not None for field in FIELDS):
                quarantined.append({"sec_accession": accession, "period": period,
                                    "reason": "no valid mapped statement values"})
                continue
            rows.append(normalized)
    rows = _complete_quarters(rows, by_accession, items_by_accession)
    frame = pd.DataFrame(rows) if rows else empty_financials()
    if rows:
        frame["filing_date"] = pd.to_datetime(frame["filing_date"])
        frame = frame.sort_values(["filing_date", "period_end", "fiscal_period", "sec_accession"]).reset_index(drop=True)
    audit = {"source": "SEC companyfacts and submissions", "cik": cik.zfill(10),
             "supported_filings": supported, "rows": len(frame),
             "quarantined_filings": quarantined,
             "missing_fields": {field: int(frame[field].isna().sum()) for field in FIELDS},
             "limits": ["Only mapped US-GAAP entity-wide concepts are included.",
                        "Quarterly operating cash flow can be derived from consecutive matching YTD totals.",
                        "Comparative EPS requires explicit share-basis review.",
                        "No exact intraday dissemination time is inferred from SEC acceptance."]}
    return frame, audit
