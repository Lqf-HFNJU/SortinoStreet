"""Collect historical financial context without inventing publication evidence."""
from __future__ import annotations

from datetime import date, timedelta
import hashlib
import json
import math
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd

from sortinostreet.data.acquisition.financials import available_after_day
from sortinostreet.data.acquisition.transport import fingerprint
from sortinostreet.data.acquisition.sources import fred, sec


# Massive classifies some single-stock ETFs as ETS. A fund may itself have a CIK.
FUND_TYPES = {"ETF", "ETS", "ETN", "ETV", "ETP", "FUND", "MF", "CEF"}
PROFILE_COLUMNS = ["as_of", "available_at", "name", "exchange", "currency", "market_cap",
                   "shares_outstanding", "sic_description", "employees", "description", "homepage",
                   "list_date", "security_type", "cik", "source", "availability_policy"]
EARNINGS_COLUMNS = ["report_date", "report_time", "fiscal_period_end", "source", "schedule_status",
                    "schedule_available_at", "schedule_announced_at", "schedule_source_url",
                    "schedule_source_sha256"]
DIVIDEND_COLUMNS = ["ex_date", "cash_amount", "pay_date", "declaration_date", "record_date", "currency",
                    "dividend_type", "id", "source", "amount_available_at",
                    "amount_announced_at", "amount_source_url"]
SPLIT_COLUMNS = ["execution_date", "split_from", "split_to", "id", "source"]


def _day(value):
    return date.fromisoformat(str(value)).isoformat()


def _optional_day(value):
    return _day(value) if value else None


def _number(value, *, positive=False):
    if isinstance(value, bool):
        raise ValueError("boolean is not a numerical financial value")
    result = float(value)
    if not math.isfinite(result) or (positive and result <= 0):
        raise ValueError("invalid financial value")
    return result


def _published(value):
    """Use exact aware instants, or conservatively gate date-only evidence."""
    stamp = pd.Timestamp(value)
    if pd.isna(stamp):
        raise ValueError("invalid publication evidence timestamp")
    if stamp.tzinfo is None:
        return available_after_day(stamp.date().isoformat())
    return stamp.tz_convert("UTC").isoformat()


def load_evidence(filename):
    """Verify local source documents before accepting curated publication metadata.

    The assertions still require human source review; a checksum proves document
    identity, not that a language model or this parser certified its contents.
    Documents resolve relative to the evidence JSON, making the bundle portable.
    """
    if not filename:
        return {"earnings": [], "dividends": [], "financial_periods": []}, None
    path = Path(filename)
    payload = json.loads(path.read_text())
    if not isinstance(payload, dict) or set(payload) - {"earnings", "dividends", "financial_periods"}:
        raise ValueError("unsupported evidence manifest structure")
    normalized = {}
    hashes = []
    for kind in ("earnings", "dividends", "financial_periods"):
        rows = payload.get(kind, [])
        if not isinstance(rows, list):
            raise ValueError("evidence groups must be arrays")
        normalized[kind] = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("symbol"):
                raise ValueError("every evidence assertion requires a symbol")
            source = urlparse(row.get("source_url", ""))
            if source.scheme != "https" or not source.netloc or source.username or source.password:
                raise ValueError("evidence requires a public HTTPS source URL")
            if source.query:
                raise ValueError("evidence source URLs must not contain query credentials")
            document = path.parent / row["document"]
            actual = hashlib.sha256(document.read_bytes()).hexdigest()
            if actual != row.get("sha256"):
                raise ValueError("evidence source document checksum mismatch")
            hashes.append(actual)
            item = dict(row)
            item["symbol"] = str(row["symbol"]).upper()
            if kind == "earnings":
                item["report_date"] = _day(row["report_date"])
                if row.get("report_time", "unknown") not in {"pre-market", "post-market", "intraday", "unknown"}:
                    raise ValueError("invalid earnings report_time")
                item["schedule_available_at"] = _published(row["schedule_announced_at"])
            elif kind == "dividends":
                item["ex_date"] = _day(row["ex_date"])
                item["cash_amount"] = _number(row["cash_amount"])
                item["amount_available_at"] = _published(row["amount_announced_at"])
            else:
                if not isinstance(row.get("allow_eps", False), bool):
                    raise ValueError("allow_eps must be a reviewed boolean decision")
                # Exact period and accession validation happens with SEC facts.
                for field in ("sec_accession", "start_date", "period_end", "fiscal_period", "fiscal_year"):
                    if field not in row:
                        raise ValueError("reviewed financial period is missing identity fields")
            normalized[kind].append(item)
    return normalized, fingerprint({"manifest": payload, "documents": hashes})


def profile_row(payload, symbol, day):
    if not isinstance(payload, dict) or payload.get("ticker") != symbol:
        raise ValueError("historical profile ticker identity mismatch")
    row = {"as_of": pd.Timestamp(day), "available_at": available_after_day(day),
           "name": payload.get("name"), "exchange": payload.get("primary_exchange"),
           "currency": payload.get("currency_name"), "market_cap": payload.get("market_cap"),
           "shares_outstanding": payload.get("weighted_shares_outstanding"),
           "sic_description": payload.get("sic_description"), "employees": payload.get("total_employees"),
           "description": payload.get("description"), "homepage": payload.get("homepage_url"),
           "list_date": _optional_day(payload.get("list_date")), "security_type": payload.get("type"),
           "cik": payload.get("cik"), "source": "massive_historical_ticker_details",
           "availability_policy": "after_vendor_snapshot_day_et"}
    for field in ("market_cap", "shares_outstanding", "employees"):
        if row[field] is not None:
            row[field] = _number(row[field])
    return row


def normalize_earnings(payload, *, evidence=None):
    if not isinstance(payload, dict):
        raise ValueError("Alpha Vantage earnings response is not an object")
    if any(payload.get(key) for key in ("Note", "Information", "Error Message")):
        raise ValueError("Alpha Vantage returned an entitlement, quota or request error")
    if not isinstance(payload.get("quarterlyEarnings"), list):
        raise ValueError("Alpha Vantage response has no quarterly earnings array")
    rows = {}
    for item in payload["quarterlyEarnings"]:
        day = _day(item["reportedDate"])
        when = item.get("reportTime")
        when = when if when in {"pre-market", "post-market", "intraday"} else "unknown"
        row = {"report_date": day, "report_time": when,
               "fiscal_period_end": _optional_day(item.get("fiscalDateEnding")),
               "source": "alpha_vantage_dates_only", "schedule_status": "unverified",
               "schedule_available_at": None, "schedule_announced_at": None,
               "schedule_source_url": None}
        if day in rows and rows[day] != row:
            raise ValueError("conflicting earnings dates in source response")
        rows[day] = row
    confirmed = set()
    for item in evidence or []:
        day = item["report_date"]
        if day in confirmed:
            raise ValueError("multiple issuer schedules for the same reporting date")
        confirmed.add(day)
        row = rows.setdefault(day, {"report_date": day, "fiscal_period_end": None})
        row.update(report_time=item.get("report_time", "unknown"), source="reviewed_issuer_schedule",
                   schedule_status="confirmed", schedule_available_at=item["schedule_available_at"],
                   schedule_announced_at=item["schedule_announced_at"],
                   schedule_source_url=item["source_url"], schedule_source_sha256=item["sha256"])
    return pd.DataFrame(list(rows.values()), columns=EARNINGS_COLUMNS).sort_values("report_date").reset_index(drop=True)


def normalize_actions(items, kind, *, evidence=None):
    rows, identities = [], {}
    for item in items:
        if kind == "dividends":
            row = {"ex_date": _day(item["ex_dividend_date"]), "cash_amount": _number(item["cash_amount"]),
                   "pay_date": _optional_day(item.get("pay_date")),
                   "declaration_date": _optional_day(item.get("declaration_date")),
                   "record_date": _optional_day(item.get("record_date")), "currency": item.get("currency"),
                   "dividend_type": item.get("distribution_type"), "id": item.get("id"),
                   "source": "massive",
                   "amount_available_at": None, "amount_announced_at": None,
                   "amount_source_url": None}
            matches = [e for e in evidence or [] if e["ex_date"] == row["ex_date"]
                       and e["cash_amount"] == row["cash_amount"]]
            if len(matches) > 1:
                raise ValueError("multiple publication assertions for one dividend")
            if matches:
                match = matches[0]
                row.update(amount_available_at=match["amount_available_at"],
                           amount_announced_at=match["amount_announced_at"],
                           amount_source_url=match["source_url"])
            identity = item.get("id") or (row["ex_date"], row["cash_amount"], row["dividend_type"])
        elif kind == "splits":
            row = {"execution_date": _day(item["execution_date"]), "split_from": _number(item["split_from"], positive=True),
                   "split_to": _number(item["split_to"], positive=True), "id": item.get("id"),
                   "source": "massive"}
            identity = item.get("id") or (row["execution_date"], row["split_from"], row["split_to"])
        else:
            raise ValueError("unsupported corporate action category")
        if identity in identities:
            if identities[identity] != (item, row):
                raise ValueError("conflicting corporate actions with the same identity")
            continue
        identities[identity] = (item, row)
        rows.append(row)
    columns = DIVIDEND_COLUMNS if kind == "dividends" else SPLIT_COLUMNS
    field = "ex_date" if kind == "dividends" else "execution_date"
    return pd.DataFrame(rows, columns=columns).sort_values(field).reset_index(drop=True)


def _fingerprints(artifacts):
    return [{"path": artifact.path, "sha256": artifact.sha256} for artifact in artifacts]


def collect(ctx):
    settings = ctx.settings.get("fundamentals", {})
    evidence, evidence_hash = load_evidence(settings.get("evidence_file") if settings.get("enabled", True) else None)
    unknown = {row["symbol"] for rows in evidence.values() for row in rows} - set(ctx.settings["dataset"]["universe"])
    if unknown:
        raise ValueError("auxiliary evidence references symbols outside the configured universe")
    if evidence_hash:
        ctx.note("reviewed_auxiliary_evidence", {"counts": {kind: len(rows) for kind, rows in evidence.items()},
                 "interpretation": "Source documents verified against the supplied publication evidence."})

    def for_symbol(symbol):
        symbol_evidence = {kind: [row for row in rows if row["symbol"] == symbol] for kind, rows in evidence.items()}
        override_cik = settings.get("symbol_ciks", {}).get(symbol)
        need_identity = settings.get("profiles", True) or not override_cik
        identity = {"ticker": symbol, "cik": str(override_cik), "type": "CS"} if override_cik else None
        if need_identity:
            relative = f".download/parts/identity/{symbol}.json"

            def identify():
                response = ctx.client("massive").get(f"/v3/reference/tickers/{symbol}", {"date": ctx.end})
                result = response.get("results") if isinstance(response, dict) else None
                if not isinstance(result, dict) or result.get("ticker") != symbol or not result.get("type"):
                    raise ValueError("historical ticker details do not identify the requested security")
                return [ctx.write_json(relative, result)]

            result = ctx.run(f"identity/{symbol}", "massive", {"symbol": symbol, "date": ctx.end}, identify)
            if result is not None:
                identity = json.loads((ctx.root / relative).read_text())

        if settings.get("profiles", True):
            days = sorted({(date.fromisoformat(ctx.start) - timedelta(days=1)).isoformat(),
                           *(session["date"] for session in ctx.sessions)})
            parts, complete = [], True
            listed = (identity or {}).get("list_date")
            for day in days:
                if listed and day < listed:
                    ctx.note("profile_before_listing", {"symbol": symbol, "date": day, "list_date": listed})
                    continue
                relative = f".download/parts/profile/{symbol}/{day}.parquet"

                def download_profile(day=day, relative=relative):
                    payload = ctx.client("massive").get(f"/v3/reference/tickers/{symbol}", {"date": day})
                    row = profile_row(payload.get("results") if isinstance(payload, dict) else None, symbol, day)
                    frame = pd.DataFrame([row], columns=PROFILE_COLUMNS).set_index("as_of")
                    return [ctx.write_frame(relative, frame)]

                result = ctx.run(f"profile/{symbol}/{day}", "massive", {"symbol": symbol, "date": day}, download_profile)
                if result is None:
                    complete = False
                else:
                    parts.extend(result)
            if complete:
                def combine_profiles():
                    frames = [ctx.load_frame(part.path) for part in parts]
                    frame = pd.concat(frames).sort_index() if frames else pd.DataFrame(columns=PROFILE_COLUMNS).set_index("as_of")
                    if frame.index.duplicated().any():
                        raise ValueError("duplicate historical profile snapshot")
                    return [ctx.write_frame(f"profile/{symbol}.parquet", frame)]

                ctx.run(f"profile/{symbol}/combine", "massive", {"parts": _fingerprints(parts)}, combine_profiles)
            ctx.note("profile_publication_limit", {"symbol": symbol,
                     "detail": "Dated vendor snapshots do not certify each field's first-publication and revision history."})

        if settings.get("corporate_actions", True):
            for kind in ("dividends", "splits"):
                horizon = (date.fromisoformat(ctx.end) + timedelta(days=366)).isoformat()
                params = {"ticker": symbol, "limit": 1000}
                field = "ex_dividend_date" if kind == "dividends" else "execution_date"
                params.update({"sort": field + ".asc", field + ".lte": horizon if kind == "dividends" else ctx.end})

                def download_actions(kind=kind, params=params):
                    items = list(ctx.client("massive").pages(f"/stocks/v1/{kind}", params))
                    frame = normalize_actions(items, kind, evidence=symbol_evidence.get(kind))
                    return [ctx.write_frame(f"corp_actions/{symbol}_{kind}.parquet", frame, index=False)]

                ctx.run(f"corporate_actions/{symbol}/{kind}", "massive",
                        {"params": params, "evidence": evidence_hash}, download_actions)

        if identity is None:
            return
        kind = str(identity.get("type", "")).strip().upper()
        if kind in FUND_TYPES:
            ctx.note("financials_not_applicable", {"symbol": symbol, "security_type": kind,
                     "detail": "Fund/ETF financial statements and company earnings dates are not requested."})
            return
        cik = override_cik or identity.get("cik")
        history_start = (pd.Timestamp(ctx.start) - pd.DateOffset(years=settings.get("history_years", 5))).date().isoformat()

        def financials():
            if not cik:
                raise ValueError("non-fund security has no historical CIK; provide symbol_ciks mapping")
            frame, audit = sec.fetch_company(ctx.client("sec"), str(cik), start=history_start, end=ctx.end,
                                             reviewed_periods=symbol_evidence["financial_periods"])
            if frame.empty:
                raise ValueError("SEC has no supported identified statements in the requested history")
            if audit["quarantined_filings"]:
                ctx.note("financials_quarantine", {"symbol": symbol, "filings": audit["quarantined_filings"]})
            ctx.note("financials_field_coverage", {"symbol": symbol, "missing_fields": audit["missing_fields"],
                     "rows": len(frame), "limits": audit["limits"]})
            return [ctx.write_frame(f"fundamentals/{symbol}.parquet", frame, index=False),
                    ctx.write_json(f".download/audit/financials/{symbol}.json", audit)]

        ctx.run(f"financials/{symbol}", "sec", {"cik": cik, "start": history_start,
                "end": ctx.end, "evidence": evidence_hash}, financials)

        if settings.get("earnings", False):
            def earnings():
                payload = ctx.client("alpha_vantage").get("/query", {"function": "EARNINGS", "symbol": symbol})
                frame = normalize_earnings(payload, evidence=symbol_evidence["earnings"])
                ctx.note("earnings_coverage", {"symbol": symbol, "dates": len(frame),
                         "verified_schedules": int((frame.schedule_status == "confirmed").sum())})
                # Preserve source history and curated future schedules. EPS, sales
                # and surprises are intentionally absent from this calendar.
                return [ctx.write_frame(f"fundamentals/{symbol}_earnings.parquet", frame, index=False)]

            ctx.run(f"earnings/{symbol}", "alpha_vantage", {"symbol": symbol, "evidence": evidence_hash}, earnings)

    if settings.get("enabled", True):
        ctx.parallel(for_symbol, ctx.settings["dataset"]["universe"])
        ctx.note("auxiliary_visibility", {"dividends": "Raw amounts retained for broker accounting; future model-visible amounts require separate publication evidence.",
                 "earnings": "Unverified future schedules remain hidden; retrospective event dates do not prove a past public schedule.",
                 "other_fundamentals": "Analyst, ownership and estimates without historical snapshots remain unavailable."})

    macro = ctx.settings.get("macro", {})
    if macro.get("enabled", True):
        # Freeze one St. Louis date for task identity, request/cache parameters,
        # pagination and audits; the host or UTC date can already be tomorrow.
        vintage_end = fred.vintage_today()
        # A month of reference history permits last/previous observations even
        # where a series is published with a delay or skips market holidays.
        reference_start = (date.fromisoformat(ctx.start) - timedelta(days=35)).isoformat()

        def macro_series(pair):
            name, identifier = pair

            def acquire():
                frame, audit = fred.fetch_series(ctx.client("fred"), identifier, reference_start,
                                                 ctx.end, vintage_end=vintage_end)
                if frame.empty or not frame["value"].notna().any():
                    raise ValueError("FRED series returned no usable observations in the requested period")
                return [ctx.write_frame(f"macro/{name}.parquet", frame),
                        ctx.write_json(f".download/audit/macro/{name}.json", audit)]

            return ctx.run(f"macro/{name}", "fred", {"series_id": identifier, "start": reference_start,
                           "end": ctx.end, "vintage_end": vintage_end}, acquire)

        ctx.parallel(macro_series, sorted(macro.get("series", {}).items()))
