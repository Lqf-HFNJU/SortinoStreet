"""NYSE sessions, including holiday-aware warmup and half-day closes."""
from __future__ import annotations

from datetime import date, timedelta

from sortinostreet.markets.us_equity_hours import equity_bar_bounds

from .errors import AcquisitionError
from .settings import NEWS_LLM_ENV, news_corrections


def build_sessions(settings):
    import exchange_calendars
    import pandas as pd

    dataset = settings["dataset"]
    start, end = date.fromisoformat(dataset["start"]), date.fromisoformat(dataset["end"])
    warmup = dataset["warmup_sessions"]
    earliest = start - timedelta(days=max(45, warmup * 2 + 30))
    calendar = exchange_calendars.get_calendar(dataset["calendar"], start=earliest.isoformat(),
                                               end=(end + timedelta(days=31)).isoformat())
    evaluation = calendar.sessions_in_range(start.isoformat(), end.isoformat())
    if len(evaluation) == 0:
        raise AcquisitionError("evaluation range has no NYSE sessions")
    before = calendar.sessions[calendar.sessions < evaluation[0]]
    if len(before) < warmup:
        raise AcquisitionError("calendar does not cover the requested warmup")
    all_sessions = before[-warmup:].append(evaluation) if warmup else evaluation
    result = []
    for session in all_sessions:
        opening, closing = calendar.session_open(session), calendar.session_close(session)
        result.append({"date": str(session.date()), "open": pd.Timestamp(opening).isoformat(),
                       "close": pd.Timestamp(closing).isoformat(),
                       "evaluation": session >= evaluation[0]})
    return result


def required_providers(settings):
    required = set()
    fundamentals, macro, news = (settings[name] for name in ("fundamentals", "macro", "news"))
    if settings["bars"]["enabled"] or settings["options"]["enabled"]:
        required.add("massive")
    if fundamentals["enabled"]:
        required.add("sec")
        if (fundamentals["profiles"] or fundamentals["corporate_actions"] or
                any(s not in fundamentals["symbol_ciks"] for s in settings["dataset"]["universe"])):
            required.add("massive")
        if fundamentals["earnings"]:
            required.add("alpha_vantage")
    if macro["enabled"]:
        if macro["series"]:
            required.add("fred")
        if macro["proxies"]:
            required.add("massive")
        if macro["btc"]:
            required.add("alpaca")
    if news["enabled"]:
        required.update(news["providers"])
        if news["classification"]["method"] == "llm":
            required.add("news_llm")
    return sorted(required)


def make_plan(settings):
    sessions = build_sessions(settings)
    start = min(settings["dataset"]["start"], sessions[0]["date"])
    end = settings["dataset"]["end"]
    equity_window = None
    if settings["bars"]["enabled"] or (settings["macro"]["enabled"] and settings["macro"]["proxies"]):
        lo, hi = equity_bar_bounds(start, end)
        equity_window = {"start_inclusive": lo.isoformat(), "end_exclusive": hi.isoformat()}
    providers = []
    for name in required_providers(settings):
        if name == "news_llm":
            classifier = settings["news"]["classification"]
            row = {"provider": name, "credential_env": [classifier["api_key_env"]]}
            for field, variable in NEWS_LLM_ENV.items():
                if classifier[field].strip():
                    row[field] = classifier[field].strip()
                else:
                    row[field + "_env"] = variable
        else:
            source = settings["providers"][name]
            row = {"provider": name, "base_url": source["base_url"],
                   "credential_env": [source[field] for field in ("api_key_env", "secret_key_env", "user_agent_env")
                                      if source.get(field)]}
            if source.get("fallback_key_env"):
                row["alternative_api_key_env"] = source["fallback_key_env"]
        override = settings["providers"].get(name, {}).get("requests_per_minute")
        row["requests_per_minute"] = override or settings["http"]["requests_per_minute"]
        providers.append(row)
    return {"dataset": settings["dataset"],
            "acquisition_start": start, "acquisition_end": end,
            "equity_bar_window": equity_window,
            "evaluation_sessions": sum(s["evaluation"] for s in sessions),
            "warmup_sessions": sum(not s["evaluation"] for s in sessions),
            "sessions": sessions, "providers": providers,
            "bars": settings["bars"], "options": settings["options"],
            "fundamentals_enabled": settings["fundamentals"]["enabled"],
            "macro": settings["macro"],
            "news_providers": settings["news"]["providers"] if settings["news"]["enabled"] else [],
            "news_timestamp_correction_seconds": news_corrections(settings["news"]),
            "news_classification": settings["news"]["classification"]["method"],
            "validation": settings["validation"],
            "notes": ["Historical options can require many per-contract requests; a plan is not an API call count.",
                      "Success means configured requests and validation completed, not universal market coverage."]}
