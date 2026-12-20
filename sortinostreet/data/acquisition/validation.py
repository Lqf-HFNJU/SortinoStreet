"""Validate declared artifacts and exercise production offline data readers."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
import json
import math
from pathlib import Path

from sortinostreet.data.minutes import InvalidMinuteBars, validate_minutes
from sortinostreet.data.news_time import finnhub_company_correction

from .context import sha256_file


def required_paths(settings):
    paths = set()
    symbols = set(settings["dataset"]["universe"]) if settings["bars"]["enabled"] else set()
    if settings["options"]["enabled"]:
        symbols.update(settings["options"]["underlyings"])
        for symbol in settings["options"]["underlyings"]:
            paths.update({f"options/{symbol}_contracts.parquet", f"options/{symbol}_first_trade.parquet"})
    if settings["macro"]["enabled"]:
        symbols.update(settings["macro"]["proxies"].values())
        paths.update(f"macro/{name}.parquet" for name in settings["macro"]["series"])
        paths.update(f"macro/proxy_{name}.parquet" for name in settings["macro"]["proxies"])
        if settings["macro"]["btc"]:
            paths.add("macro/spot_btc.parquet")
    paths.update(f"bars/{symbol}/1min.parquet" for symbol in symbols)
    if settings["news"]["enabled"]:
        paths.update(f"news/{symbol}.jsonl" for symbol in settings["dataset"]["universe"])
        paths.update({"news/macro.jsonl", "news/macro.classification.json"})
    if settings["fundamentals"]["enabled"]:
        for symbol in settings["dataset"]["universe"]:
            if settings["fundamentals"]["profiles"]:
                paths.add(f"profile/{symbol}.parquet")
            if settings["fundamentals"]["corporate_actions"]:
                paths.update(f"corp_actions/{symbol}_{kind}.parquet" for kind in ("dividends", "splits"))
    return paths


@dataclass
class _Report:
    errors: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)

    def result(self, *, bars_enabled, usable=()):
        return {"passed": not self.errors,
                "backtest_ready": not self.errors and bars_enabled and bool(usable),
                "usable_evaluation_symbols": list(usable),
                "errors": self.errors, "warnings": self.warnings, "reader_checks": self.checks,
                "scope": "Checks configured artifacts, source coverage and offline readers. "
                         "Coverage warnings describe gaps in observed data."}


class _InvalidData(ValueError):
    """A validation failure whose message contains no provider payloads."""


def _reason(stage, exc):
    return f"{stage}: {exc if isinstance(exc, (_InvalidData, InvalidMinuteBars)) else type(exc).__name__}"


def _option_bounds(path, parquet):
    """Reuse the footer already read for row counts, even with 100k+ contracts."""
    import pandas as pd

    if not parquet.num_rows:
        return None
    columns = parquet.schema.names
    if not {"open", "high", "low", "close", "volume"}.issubset(columns):
        raise _InvalidData("option bars missing OHLCV columns")
    if "timestamp" in columns:
        column = columns.index("timestamp")
        stats = [parquet.row_group(i).column(column).statistics for i in range(parquet.num_row_groups)]
        if all(s is not None and s.has_min_max for s in stats):
            start = pd.Timestamp(min(s.min for s in stats))
            end = pd.Timestamp(max(s.max for s in stats))
            if start.tz is None or end.tz is None:
                raise _InvalidData("option timestamps must include a time zone")
            return start.value, end.value
    # Parquet writers can omit column statistics or use an unnamed index.
    index = pd.read_parquet(path, columns=[]).index
    if not isinstance(index, pd.DatetimeIndex) or index.tz is None or index.hasnans:
        raise _InvalidData("invalid option bar index")
    return index.min().value, index.max().value


def _check_article(row, macro, providers, news):
    published, available, updated = (row.get(k) for k in ("published_at", "available_at", "updated_at"))
    times = (published, available) if updated is None else (published, available, updated)
    if (not all(type(t) in (int, float) and math.isfinite(t) and t > 0 for t in times)
            or available < max(published, updated or published)):
        raise _InvalidData("missing or invalid news availability timestamp")
    if row.get("provider") == "finnhub":
        original = row.get("source_published_at")
        if not isinstance(row.get("source"), str):
            raise _InvalidData("invalid Finnhub publisher")
        correction = finnhub_company_correction(row["source"], news["timestamp_correction_seconds"].get("finnhub"))
        lag = news["availability_lag_seconds"]
        if (type(original) is not int or original <= 0 or published != original + correction
                or row.get("timestamp_correction_seconds") != correction
                or row.get("availability_lag_seconds") != lag
                or available != max(published, updated or published) + lag):
            raise _InvalidData("inconsistent Finnhub publication or availability time")
    if not isinstance(row.get("headline"), str) or not row["headline"].strip():
        raise _InvalidData("missing news headline")
    if row.get("provider"):
        providers[row["provider"]] += 1
    if macro and type(row.get("is_macro")) is not bool:
        raise _InvalidData("market-wide article lacks an explicit boolean is_macro label")


def _check_classification(audit, articles, positives):
    verdicts = audit["verdicts"]
    if not isinstance(verdicts, list) or any(type(v.get("is_macro")) is not bool for v in verdicts):
        raise _InvalidData("expected explicit boolean verdicts in the classification audit")
    # Each distinct classification input labels at least one article. Multiple
    # providers or revisions may reuse the same verdict.
    yes = sum(v["is_macro"] for v in verdicts)
    no = len(verdicts) - yes
    if (audit["articles"] != articles or audit["macro_rows"] != positives
            or audit["classified"] != audit["distinct_inputs"] or audit["classified"] != len(verdicts)
            or yes > positives or no > articles - positives
            or bool(yes) != bool(positives) or bool(no) != bool(articles - positives)):
        raise _InvalidData("classification counts or verdicts disagree with the market-wide feed")


def _verify_files(root, files, settings, report):
    import pyarrow.parquet as pq

    options, providers = {}, Counter()
    positives = 0
    classification = None
    for name in sorted(required_paths(settings) - files.keys()):
        report.errors.append({"path": name, "reason": "required artifact was not completed in this build"})
    for name, metadata in files.items():
        path = (root / name).resolve()
        if not path.is_relative_to(root) or name.startswith(".download/"):
            report.errors.append({"path": name, "reason": "invalid manifest artifact path"})
            continue
        try:
            if path.stat().st_size != metadata["bytes"] or sha256_file(path) != metadata["sha256"]:
                raise _InvalidData("artifact hash or size mismatch")
            if path.suffix == ".parquet":
                parquet = pq.read_metadata(path)
                if parquet.num_rows != metadata["rows"]:
                    raise _InvalidData("parquet row count mismatch")
                if name.startswith("options/bars/"):
                    options[path.stem] = _option_bounds(path, parquet)
            elif path.suffix == ".jsonl":
                count = 0
                with path.open() as stream:
                    for line in stream:
                        if not line.strip():
                            continue
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise _InvalidData("expected a JSON object per line")
                        if name.startswith("news/"):
                            macro = name == "news/macro.jsonl"
                            _check_article(row, macro, providers, settings["news"])
                            if macro:
                                positives += row["is_macro"]
                        count += 1
                if count != metadata["rows"]:
                    raise _InvalidData("JSONL row count mismatch")
            elif path.suffix == ".json":
                if name == "news/macro.classification.json":
                    classification = json.loads(path.read_text())
                else:
                    json.loads(path.read_text())
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
            report.errors.append({"path": name, "reason": _reason("artifact validation failed", exc)})
    if settings["news"]["enabled"] and not report.errors:
        try:
            _check_classification(classification, files["news/macro.jsonl"]["rows"], positives)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            report.errors.append({"path": "news/macro.classification.json", "reason": _reason("news audit failed", exc)})
        if providers:
            for name in sorted(set(settings["news"]["providers"]) - providers.keys()):
                report.warnings.append({"provider": name, "reason": "no news records from this configured provider"})
    return options


def _check_options(store, underlyings, bounds, first, last, report):
    import pandas as pd

    start, end = pd.Timestamp(first).value, pd.Timestamp(last).value
    for symbol in underlyings:
        try:
            contracts = store.read_df(store.option_contracts(symbol))
            index = store.read_df(store.root / f"options/{symbol}_first_trade.parquet")
            if contracts.empty:
                raise _InvalidData("no contracts discovered for configured underlying")
            if (not contracts["occ"].is_unique or not index["occ"].is_unique
                    or not index["occ"].isin(contracts["occ"]).all()
                    or index["first_ns"].isna().any()
                    or not pd.api.types.is_integer_dtype(index["first_ns"])):
                raise _InvalidData("duplicate contract or invalid first-trade index")
            first_ns = dict(zip(index["occ"], index["first_ns"]))
            usable = False
            for contract in contracts.itertuples(index=False):
                occ = contract.occ
                side = {"call": "C", "put": "P"}.get(contract.type)
                expiry = str(contract.expiry)[2:10].replace("-", "")
                if (contract.underlying != symbol or not side or
                        occ != f"O:{symbol}{expiry}{side}{round(contract.strike * 1000):08d}"):
                    raise _InvalidData("option metadata disagrees with its OCC symbol")
                if occ not in bounds:
                    raise _InvalidData(f"missing per-contract result for {occ}")
                # An empty result has a file but no first trade.
                interval = bounds.pop(occ)
                if first_ns.get(occ) != (interval[0] if interval else None):
                    raise _InvalidData(f"first-trade index disagrees with bars for {occ}")
                if interval and interval[1] >= start and interval[0] < end:
                    usable = True
            if not usable:
                raise _InvalidData("no option trades during evaluation")
            report.checks.append({"symbol": symbol, "check": "option contracts, bars and first trades",
                                  "contracts": len(contracts), "with_trades": len(index)})
        except Exception as exc:
            report.errors.append({"symbol": symbol, "reason": _reason("option validation failed", exc)})
    if bounds and not report.errors:
        report.errors.append({"reason": "option bar files without a matching contract", "files": len(bounds)})


def _check_bars(root, files, settings, sessions, bars, report):
    import pandas as pd

    opens = pd.to_datetime([s["open"] for s in sessions], utc=True)
    closes = pd.to_datetime([s["close"] for s in sessions], utc=True)
    evaluation = [s["evaluation"] for s in sessions]
    evaluation_dates = [s["date"] for s in sessions if s["evaluation"]]
    boundaries = opens[evaluation][0], closes[evaluation][-1]
    allowed = set(settings["validation"]["allow_empty_symbols"])
    strict = set(settings["validation"].get("require_regular_coverage", []))
    min_coverage = settings["validation"]["min_regular_coverage"]
    expected = (closes - opens) / pd.Timedelta(minutes=1)
    usable, observed_dates = [], set()
    for name in sorted(n for n in files if n.startswith("bars/") and n.endswith("/1min.parquet")):
        symbol = name.split("/")[1]
        try:
            frame = pd.read_parquet(root / name)
            validate_minutes(frame)
            index = frame.index
            counts = index.searchsorted(closes) - index.searchsorted(opens)
            dates = {s["date"] for s, count in zip(sessions, counts) if s["evaluation"] and count}
            if not dates:
                detail = {"symbol": symbol, "reason": "no regular-session bars during evaluation"}
                (report.warnings if symbol in allowed else report.errors).append(detail)
                continue
            if symbol in settings["dataset"]["universe"]:
                usable.append(symbol)
                observed_dates.update(dates)
            # Required symbols must support indicator history during warmup as well.
            sparse = [s["date"] for s, n, minutes in zip(sessions, counts, expected)
                      if (s["evaluation"] or symbol in strict) and (n == 0 or n < minutes * min_coverage)]
            if sparse and symbol in strict:
                report.errors.append({"symbol": symbol, "dates": sparse, "threshold": min_coverage,
                                      "reason": "required regular-session coverage not met"})
            elif sparse:
                report.warnings.append({"symbol": symbol, "sparse_sessions": len(sparse),
                                        "empty_sessions": len(evaluation_dates) - len(dates),
                                        "reason": "observed source sparsity"})
            for instant in boundaries:
                if index[0] > instant:
                    report.warnings.append({"symbol": symbol, "reason": "no observed quote at evaluation boundary",
                                            "at": instant.isoformat()})
                    continue
                quote = bars.get_quote(symbol, as_of=instant)
                if not math.isfinite(quote.last) or quote.last <= 0:
                    raise _InvalidData("offline quote is invalid")
                bars.get_bars(symbol, "1day", 200, as_of=instant)
            report.checks.append({"symbol": symbol, "check": "production offline quote and daily-bar readers"})
        except Exception as exc:
            report.errors.append({"symbol": symbol, "reason": _reason("offline bars validation failed", exc)})
    # Thin securities can legitimately have gaps. A day with no tradable
    # observations across the entire configured universe cannot be replayed.
    missing = [day for day in evaluation_dates if day not in observed_dates]
    if settings["bars"]["enabled"] and missing:
        if usable:
            report.errors.append({"reason": "no configured symbol has regular-session bars on evaluation dates",
                                  "dates": missing})
        else:
            report.warnings.append({"reason": "no configured trading symbol has usable evaluation bars"})
    return usable


def _check_fundamentals(store, settings, manifest, reader, first, last, report):
    from .auxiliary import FUND_TYPES

    config, files = settings["fundamentals"], manifest["files"]
    acquisition = manifest.get("acquisition", {})
    funds = {o["symbol"] for o in acquisition.get("observations", [])
             if o.get("kind") == "financials_not_applicable"}
    for symbol in settings["dataset"]["universe"]:
        try:
            if config["profiles"]:
                profile = store.read_df(store.profile(symbol))
                if profile.empty:
                    raise _InvalidData("empty security profile")
                if "security_type" in profile and profile["security_type"].iloc[-1] in FUND_TYPES:
                    funds.add(symbol)
            snapshot = reader.get_fundamentals(symbol, as_of=first)
            reader.corporate_actions(symbol, as_of=first)
            path = f"fundamentals/{symbol}.parquet"
            if symbol not in funds:
                if not files.get(path, {}).get("rows"):
                    raise _InvalidData("missing or empty company financial statements")
                if config["earnings"] and not files.get(f"fundamentals/{symbol}_earnings.parquet", {}).get("rows"):
                    raise _InvalidData("missing or empty company earnings calendar")
                financials = snapshot["financials"]
                if not financials.get("period_end"):
                    if not reader.get_fundamentals(symbol, as_of=last)["financials"].get("period_end"):
                        raise _InvalidData("no company financial statement visible by the last session")
                    report.warnings.append({"symbol": symbol, "reason": "no financial statement at evaluation start"})
                else:
                    missing = [k for k in ("revenue", "net_income", "eps_diluted")
                               if financials.get("ttm", {}).get(k) is None]
                    if missing:
                        report.warnings.append({"symbol": symbol, "fields": missing,
                                                "reason": "TTM fields unavailable at evaluation start"})
            report.checks.append({"symbol": symbol, "check": "production financials and corporate-action readers"})
        except Exception as exc:
            report.errors.append({"symbol": symbol, "reason": _reason("financials validation failed", exc)})


def _check_news(settings, reader, last, report):
    company_count = 0
    for symbol in settings["dataset"]["universe"]:
        try:
            company_count += len(reader.get_news(symbol, as_of=last))
            report.checks.append({"symbol": symbol, "check": "production news reader"})
        except Exception as exc:
            report.errors.append({"symbol": symbol, "reason": _reason("offline news reader failed", exc)})
    if not company_count:
        report.warnings.append({"reason": "no company news visible at the last session close"})
    try:
        if not reader.get_macro_news(as_of=last):
            report.warnings.append({"reason": "no classified macro news visible at the last session close"})
        report.checks.append({"check": "all market-wide articles classified with explicit booleans"})
    except Exception as exc:
        report.errors.append({"reason": _reason("macro news validation failed", exc)})


def _check_macro(settings, files, reader, first, last, report):
    for name in settings["series"]:
        try:
            if not files[f"macro/{name}.parquet"]["rows"] or reader._series_point(name, last) is None:
                raise _InvalidData("no macro observation visible by the last session")
        except Exception as exc:
            report.errors.append({"series": name, "reason": _reason("macro series validation failed", exc)})
    for name, symbol in settings["proxies"].items():
        if files[f"macro/proxy_{name}.parquet"]["rows"] != files[f"bars/{symbol}/1min.parquet"]["rows"]:
            report.errors.append({"series": name, "reason": "proxy row count differs from its minute bars"})
    try:
        reader.get_macro(as_of=first)
        latest = reader.get_macro(as_of=last)
        if settings["btc"]:
            btc = latest.get("market_proxies", {}).get("BTC")
            if not btc or datetime.fromisoformat(btc["as_of"]) < first:
                report.errors.append({"series": "spot_btc", "reason": "no BTC/USD minutes during evaluation"})
        report.checks.append({"check": "production macro reader at both evaluation boundaries"})
    except Exception as exc:
        report.errors.append({"reason": _reason("macro reader validation failed", exc)})


def validate(root, manifest, settings, sessions):
    """Check artifact consistency, coverage and the configured production readers."""
    from sortinostreet.data.store import Store
    from sortinostreet.data.providers.offline import OfflineBarsFeed, OfflineFundamentals, OfflineMacro, OfflineNewsFeed
    from sortinostreet.markets.us_equity_hours import RegularSchedule

    root = Path(root).resolve()
    report = _Report()
    # validate_existing supplies a freshly computed exchange calendar. Verify
    # the same instants (including warmup) that replay will read from disk.
    try:
        schedule = RegularSchedule.from_manifest(manifest, "America/New_York")
        if schedule.sessions:
            expected = RegularSchedule.from_rows(sessions, "America/New_York")
            if schedule.sessions != expected.sessions:
                raise _InvalidData("stored session dates or hours differ from the exchange calendar")
            evaluation = {row["date"]: row["evaluation"] for row in sessions}
            for row in manifest["acquisition"]["plan"]["sessions"]:
                if "evaluation" in row and row["evaluation"] != evaluation[row["date"]]:
                    raise _InvalidData("stored warmup and evaluation dates differ from the configured range")
    except (KeyError, ValueError, TypeError, OverflowError) as exc:
        report.errors.append({"reason": _reason("invalid dataset calendar", exc)})
        return report.result(bars_enabled=settings["bars"]["enabled"])

    files = manifest.get("files", {})
    bounds = _verify_files(root, files, settings, report)
    if report.errors:
        return report.result(bars_enabled=settings["bars"]["enabled"])

    store = Store(root)
    bars = OfflineBarsFeed(store, "America/New_York", "1min", schedule=schedule)
    evaluated = [s for s in sessions if s["evaluation"]]
    first, last = datetime.fromisoformat(evaluated[0]["open"]), datetime.fromisoformat(evaluated[-1]["close"])
    usable = _check_bars(root, files, settings, sessions, bars, report)
    if settings["options"]["enabled"]:
        _check_options(store, settings["options"]["underlyings"], bounds, first, last, report)
    if settings["fundamentals"]["enabled"]:
        fundamentals = OfflineFundamentals(store, "America/New_York", bars.get_quote)
        _check_fundamentals(store, settings, manifest, fundamentals, first, last, report)
    if settings["news"]["enabled"]:
        _check_news(settings, OfflineNewsFeed(store), last, report)
    if settings["macro"]["enabled"]:
        macro = OfflineMacro(store, "America/New_York", schedule=schedule)
        _check_macro(settings["macro"], files, macro, first, last, report)
    if settings["dataset"]["warmup_sessions"] < 200:
        report.warnings.append({"reason": "warmup does not supply a full 200-session daily indicator history",
                                "warmup_sessions": settings["dataset"]["warmup_sessions"]})
    return report.result(bars_enabled=settings["bars"]["enabled"], usable=usable)
