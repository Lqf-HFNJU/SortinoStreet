"""Download raw market observations, historical option chains, and visibility indexes."""
from __future__ import annotations

from datetime import date, timedelta
from collections import Counter

import pandas as pd

from sortinostreet.data.acquisition.sources import massive
from sortinostreet.markets.us_equity_hours import overnight_bounds


def date_chunks(start: str, end: str, days: int) -> list[tuple[str, str]]:
    cursor, last = date.fromisoformat(start), date.fromisoformat(end)
    if days < 1 or cursor > last:
        raise ValueError("date chunks require a positive size and an ordered date range")
    chunks = []
    while cursor <= last:
        stop = min(last, cursor + timedelta(days=days - 1))
        chunks.append((cursor.isoformat(), stop.isoformat()))
        cursor = stop + timedelta(days=1)
    return chunks


def artifact_inputs(artifacts) -> list[dict]:
    return [{"path": item.path, "sha256": item.sha256} for item in artifacts]


def first_trade_frame(contract_bars: list[tuple[str, pd.DataFrame]]) -> pd.DataFrame:
    """The first observed trade in the acquisition window, not a listing timestamp."""
    values = []
    for occ, frame in contract_bars:
        if frame.empty:
            continue
        if frame.index.tz is None or not frame.index.is_monotonic_increasing or not frame.index.is_unique:
            raise ValueError("first-trade indexes require sorted unique timezone-aware bars")
        values.append((occ, pd.Timestamp(frame.index[0]).tz_convert("UTC").value))
    if len({occ for occ, _ in values}) != len(values):
        raise ValueError("first-trade input contains duplicate contracts")
    return pd.DataFrame(values, columns=["occ", "first_ns"]).astype({"occ": "str", "first_ns": "int64"})


def next_session(day: str, calendar_name: str) -> str:
    import exchange_calendars

    after = pd.Timestamp(day) + pd.Timedelta(days=1)
    calendar = exchange_calendars.get_calendar(calendar_name, start=after - pd.Timedelta(days=7),
                                                end=after + pd.Timedelta(days=30))
    return str(calendar.date_to_session(after, direction="next").date())


def _frame(ctx, path: str) -> pd.DataFrame:
    frame = ctx.load_frame(path)
    if frame is None:
        raise ValueError(f"required downloaded artifact is missing: {path}")
    return frame


def _collect_symbol_bars(ctx, symbol: str):
    parts = []
    complete = True
    for lo, hi in date_chunks(ctx.start, ctx.end, ctx.settings["bars"]["chunk_days"]):
        relative = f".download/parts/market/bars/{symbol}/{lo}_{hi}.parquet"
        request = {"symbol": symbol, "start": lo, "end": hi, "frequency": "1min", "adjusted": False}

        def acquire(relative=relative, lo=lo, hi=hi):
            frame = massive.fetch_bars(ctx.client("massive"), symbol, lo, hi)
            return [ctx.write_frame(relative, frame)]

        result = ctx.run(f"market:bars:{symbol}:{lo}:{hi}", "massive", request, acquire)
        if result is None:
            complete = False
        else:
            parts.extend(result)
    if not complete:
        ctx.note("incomplete_market_bars", {"symbol": symbol, "start": ctx.start, "end": ctx.end})
        return None
    destination = f"bars/{symbol}/1min.parquet"

    def combine():
        frame = massive.merge_bars([_frame(ctx, item.path) for item in parts])
        return [ctx.write_frame(destination, frame)]

    return ctx.run(f"market:bars:{symbol}:combine", "local",
                   {"inputs": artifact_inputs(parts)}, combine)


def coverage(frame: pd.DataFrame, sessions: list[dict], *, max_gap_minutes: int) -> list[dict]:
    """Report source bars against actual sessions, without inferring executable quotes."""
    rows = []
    for session in sessions:
        opening, closing = pd.Timestamp(session["open"]), pd.Timestamp(session["close"])
        expected = pd.date_range(opening, closing, freq="min", inclusive="left")
        seen = frame.index[(frame.index >= opening) & (frame.index < closing)]
        absent = ~expected.isin(seen)
        longest = run = 0
        for missing in absent:
            run = run + 1 if missing else 0
            longest = max(longest, run)
        overnight = overnight_bounds(date.fromisoformat(session["date"]))
        overnight_minutes = 0
        if overnight:
            overnight_minutes = int(frame.index.searchsorted(overnight[1])
                                    - frame.index.searchsorted(overnight[0]))
        rows.append({"date": session["date"], "evaluation": session["evaluation"],
                     "observed_overnight_minutes": overnight_minutes,
                     "expected_regular_minutes": len(expected), "observed_regular_minutes": len(seen),
                     "regular_coverage": len(seen) / len(expected) if len(expected) else None,
                     "longest_missing_run_minutes": longest,
                     "large_gap": longest > max_gap_minutes})
    return rows


def _write_coverage(ctx, symbols):
    """Report overnight activity separately from regular-session coverage."""
    report = {}
    for symbol in symbols:
        frame = _frame(ctx, f"bars/{symbol}/1min.parquet")
        by_day = coverage(frame, ctx.sessions,
                          max_gap_minutes=ctx.settings["validation"]["max_gap_minutes"])
        report[symbol] = {"rows": len(frame), "sessions": by_day,
                          "first_observation": None if frame.empty else frame.index[0].isoformat(),
                          "last_observation": None if frame.empty else frame.index[-1].isoformat()}
        if frame.empty and symbol not in ctx.settings["validation"]["allow_empty_symbols"]:
            ctx.note("empty_market_symbol", {"symbol": symbol, "required_review": True,
                                              "reason": "No source bars; listing history and source coverage need review."})
        sparse = [row for row in by_day if row["regular_coverage"] is not None
                  and row["regular_coverage"] < ctx.settings["validation"]["min_regular_coverage"]]
        if sparse:
            ctx.note("sparse_market_bars", {"symbol": symbol, "sessions": len(sparse),
                                           "policy": "Source observations retained without filling or cross-provider patching."})
    return ctx.write_json("audit/market_coverage.json", {
        "symbols": report, "minute_labels": "interval_start", "timezone": "UTC",
        "adjusted": False, "missing_bar_policy": "no_synthetic_observations",
        "interpretation": "Coverage describes qualifying source aggregates, not continuous quotes or executable liquidity."})


def _bars_audit(ctx, symbols: list[str], bar_results: dict):
    all_artifacts = [item for symbol in symbols for item in bar_results.get(symbol, [])]
    if len(bar_results) != len(symbols):
        return

    request = {"inputs": artifact_inputs(all_artifacts), "sessions": ctx.sessions,
               "validation": ctx.settings["validation"]}
    ctx.run("market:coverage", "local", request, lambda: [_write_coverage(ctx, symbols)])


def _snapshot_strike_bounds(ctx, underlying: str, day: str):
    band = ctx.settings["options"]["strike_band"]
    if band is None:
        return None
    frame = _frame(ctx, f"bars/{underlying}/1min.parquet")
    opening = pd.Timestamp(f"{day} 09:30:00", tz="America/New_York").tz_convert("UTC")
    visible = frame[frame.index < opening]
    if visible.empty:
        raise ValueError("a strike band requires an observed underlying price before the reference session open")
    spot = float(visible.iloc[-1].close)
    return spot * (1 - band), spot * (1 + band)


def _discover(ctx, underlying: str, days: list[str], expiry_end: str):
    parts, exclusion_parts = [], []
    complete = True
    for day in days:
        for expired in (False, True):
            flag = str(expired).lower()
            base = f".download/parts/market/contracts/{underlying}/{day}_{flag}"
            bar_path = f"bars/{underlying}/1min.parquet"
            # Include the price input in the fingerprint only when a strike filter is requested.
            price_dependency = None
            if ctx.settings["options"]["strike_band"] is not None:
                import hashlib
                path = ctx.root / bar_path
                if path.exists():
                    price_dependency = hashlib.sha256(path.read_bytes()).hexdigest()
            request = {"underlying": underlying, "as_of": day, "expired": expired,
                       "expiry_start": ctx.start, "expiry_end": expiry_end,
                       "strike_band": ctx.settings["options"]["strike_band"],
                       "underlying_bars_sha256": price_dependency,
                       "exclude_nonstandard": ctx.settings["options"]["exclude_nonstandard"]}

            def acquire(base=base, day=day, expired=expired):
                bounds = _snapshot_strike_bounds(ctx, underlying, day)
                frame, exclusions = massive.fetch_contracts(
                    ctx.client("massive"), underlying, day, ctx.start, expiry_end, expired=expired,
                    strike_bounds=bounds, exclude_nonstandard=ctx.settings["options"]["exclude_nonstandard"])
                return [ctx.write_frame(base + ".parquet", frame, index=False),
                        ctx.write_jsonl(base + "_excluded.jsonl", exclusions)]

            result = ctx.run(f"market:contracts:{underlying}:{day}:{flag}", "massive", request, acquire)
            if result is None:
                complete = False
            else:
                parts.append(result[0])
                exclusion_parts.append(result[1])
    if not complete:
        ctx.note("incomplete_option_discovery", {"underlying": underlying})
        return None

    def combine():
        frame = massive.merge_contracts([_frame(ctx, item.path) for item in parts])
        exclusions = {}
        for item in exclusion_parts:
            for row in ctx.load_jsonl(item.path):
                # Preserve differing specifications across snapshots as separate audit records.
                import json
                exclusions[json.dumps(row, sort_keys=True)] = row
        return [ctx.write_frame(f"options/{underlying}_contracts.parquet", frame, index=False),
                ctx.write_jsonl(f"audit/options/{underlying}_excluded.jsonl", list(exclusions.values()))]

    return ctx.run(f"market:contracts:{underlying}:combine", "local",
                   {"inputs": artifact_inputs(parts + exclusion_parts)}, combine)


def _collect_option(ctx, row: dict):
    occ = row["occ"]
    end = min(ctx.end, row["expiry"])
    path = f"options/bars/{occ}.parquet"

    def acquire():
        frame = massive.fetch_bars(ctx.client("massive"), occ, ctx.start, end)
        return [ctx.write_frame(path, frame)]

    return ctx.run(f"market:option-bars:{occ}", "massive",
                   {"occ": occ, "start": ctx.start, "end": end, "frequency": "1min", "adjusted": False},
                   acquire)


def _index_options(ctx, underlying: str, discovery_result, rows: list[dict], bar_results: list):
    if any(result is None for result in bar_results):
        ctx.note("incomplete_option_bars", {"underlying": underlying,
                                             "failed_contracts": sum(result is None for result in bar_results)})
        return
    bar_artifacts = [artifact for result in bar_results for artifact in result]

    def build():
        first = []
        reference_counts = Counter((row["expiry"], row["type"]) for row in rows)
        expiries = sorted({row["expiry"] for row in rows})
        expiry_counts = {(session["date"], kind, expiry): {"contracts": 0, "minute_rows": 0}
                         for session in ctx.sessions for kind in ("call", "put") for expiry in expiries}
        counts = {session["date"]: {"call": {"contracts": 0, "minute_rows": 0},
                                      "put": {"contracts": 0, "minute_rows": 0}}
                  for session in ctx.sessions}
        nonempty = minutes = 0
        for row, result in zip(rows, bar_results):
            frame = _frame(ctx, result[0].path)
            if frame.empty:
                continue
            nonempty += 1
            minutes += len(frame)
            first.extend(first_trade_frame([(row["occ"], frame)]).to_dict("records"))
            local_days = pd.Series(frame.index.tz_convert("America/New_York").strftime("%Y-%m-%d"))
            for day, amount in local_days.value_counts().items():
                if day not in counts:
                    raise ValueError(f"option bars fall outside the exchange calendar: {row['occ']} {day}")
                counts[day][row["type"]]["contracts"] += 1
                counts[day][row["type"]]["minute_rows"] += int(amount)
                expiry_counts[(day, row["type"], row["expiry"])]["contracts"] += 1
                expiry_counts[(day, row["type"], row["expiry"])]["minute_rows"] += int(amount)
        index = pd.DataFrame(first, columns=["occ", "first_ns"]).astype({"occ": "str", "first_ns": "int64"})
        return [ctx.write_frame(f"options/{underlying}_first_trade.parquet", index, index=False),
                ctx.write_json(f"audit/options/{underlying}_coverage.json", {
                    "reference_contracts": len(rows), "nonempty_contracts": nonempty,
                    "successful_empty_contracts": len(rows) - nonempty, "minute_rows": minutes,
                    "by_session_and_type": counts,
                    "by_session_type_expiry": [
                        {"date": day, "type": kind, "expiry": expiry,
                         "unexpired_reference_contracts": reference_counts[(expiry, kind)] if expiry >= day else 0,
                         **values} for (day, kind, expiry), values in expiry_counts.items()],
                    "first_trade_meaning": "First observed minute in this dataset; not the actual listing time.",
                    "historical_reference_limit": "Merged daily references can reflect late supplier updates; actual bars determine runtime visibility.",
                    "scope": "Minute trade aggregates, not historical bid/ask, open interest, IV, or Greeks."})]

    ctx.run(f"market:first-trade:{underlying}", "local",
            {"inputs": artifact_inputs(discovery_result + bar_artifacts), "sessions": ctx.sessions}, build)


def collect(ctx) -> None:
    settings = ctx.settings
    macro = settings["macro"]
    proxies = macro["proxies"] if macro["enabled"] else {}
    symbols = set(settings["dataset"]["universe"] if settings["bars"]["enabled"] else [])
    symbols.update(proxies.values())
    if settings["options"]["enabled"]:
        symbols.update(settings["options"]["underlyings"])
    symbols = sorted(symbols)
    results = ctx.parallel(lambda symbol: _collect_symbol_bars(ctx, symbol), symbols)
    bar_results = {symbol: result for symbol, result in zip(symbols, results) if result is not None}
    _bars_audit(ctx, symbols, bar_results)
    for name, symbol in proxies.items():
        if symbol not in bar_results:
            continue

        def proxy(name=name, symbol=symbol):
            return [ctx.write_frame(f"macro/proxy_{name}.parquet", _frame(ctx, f"bars/{symbol}/1min.parquet"))]

        ctx.run(f"market:proxy:{name}", "local", {"inputs": artifact_inputs(bar_results[symbol]),
                                                 "symbol": symbol, "name": name}, proxy)

    if not settings["options"]["enabled"]:
        return
    option_settings = settings["options"]
    days = [session["date"] for session in ctx.sessions]
    if option_settings["include_next_session"]:
        days.append(next_session(ctx.end, settings["dataset"]["calendar"]))
    expiry_end = (date.fromisoformat(ctx.end) + timedelta(days=option_settings["max_dte"])).isoformat()
    ctx.note("option_collection_scope", {"expiry_start": ctx.start, "expiry_end": expiry_end,
                                         "strike_band": option_settings["strike_band"],
                                         "reference_sessions": days,
                                         "bars_end": ctx.end})
    for underlying in option_settings["underlyings"]:
        discovery = _discover(ctx, underlying, days, expiry_end)
        if discovery is None:
            continue
        rows = _frame(ctx, discovery[0].path).to_dict("records")
        bars = ctx.parallel(lambda row: _collect_option(ctx, row), rows)
        _index_options(ctx, underlying, discovery, rows, bars)
