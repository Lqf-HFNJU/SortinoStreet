"""Validated download settings; credentials are resolved from the environment."""
from __future__ import annotations

from datetime import date
import os
from pathlib import Path
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import yaml

from sortinostreet.data.news_time import FINNHUB_BENZINGA_SECONDS
from sortinostreet.markets.universe import DEFAULT_CATALOG

from .errors import AcquisitionError


class SettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Dataset(SettingsModel):
    name: str
    root: str = "datasets"
    start: str
    end: str
    warmup_sessions: int = Field(default=10, ge=0, le=2000)
    calendar: Literal["XNYS"] = "XNYS"
    universe: list[str] = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def name_safe(cls, value):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
            raise ValueError("dataset name must be a single safe directory name")
        return value

    @field_validator("start", "end")
    @classmethod
    def iso_date(cls, value):
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError("dates must be YYYY-MM-DD strings")
        return value

    @field_validator("universe")
    @classmethod
    def symbols(cls, values):
        return validate_symbols(values)

    @model_validator(mode="after")
    def date_order(self):
        if self.end < self.start:
            raise ValueError("dataset.end must not precede dataset.start")
        return self


def validate_symbols(values):
    result = []
    for value in values:
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,19}", value):
            raise ValueError("symbols must be uppercase ticker names, not paths")
        if value not in result:
            result.append(value)
    return result


class HTTP(SettingsModel):
    timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    retries: int = Field(default=4, ge=0, le=10)
    backoff_seconds: float = Field(default=1.0, ge=0, le=30)
    requests_per_minute: float = Field(default=120.0, gt=0)


class Provider(SettingsModel):
    base_url: str
    api_key_env: str = ""
    fallback_key_env: str = ""
    secret_key_env: str = ""
    user_agent_env: str = ""
    requests_per_minute: float | None = Field(default=None, gt=0)

    @field_validator("base_url")
    @classmethod
    def url_safe(cls, value):
        from urllib.parse import urlsplit
        parsed = urlsplit(value)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            raise ValueError("base_url must be an HTTP(S) origin/path")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("base_url must not contain credentials, query, or fragment")
        return value.rstrip("/")

    @field_validator("api_key_env", "fallback_key_env", "secret_key_env", "user_agent_env")
    @classmethod
    def env_name(cls, value):
        if value and not re.fullmatch(r"[A-Z_][A-Z0-9_]*", value):
            raise ValueError("credential fields contain environment variable names only")
        return value


def provider_defaults():
    return {
        "massive": Provider(base_url="https://api.massive.com", api_key_env="MASSIVE_API_KEY",
                            fallback_key_env="POLYGON_API_KEY"),
        "fred": Provider(base_url="https://api.stlouisfed.org", api_key_env="FRED_API_KEY"),
        "sec": Provider(base_url="https://data.sec.gov", user_agent_env="SEC_USER_AGENT",
                        requests_per_minute=120.0),
        "alpaca": Provider(base_url="https://data.alpaca.markets", api_key_env="ALPACA_API_KEY",
                           secret_key_env="ALPACA_SECRET_KEY"),
        "finnhub": Provider(base_url="https://finnhub.io/api/v1", api_key_env="FINNHUB_API_KEY",
                            requests_per_minute=50.0),
        "alpha_vantage": Provider(base_url="https://www.alphavantage.co",
                                  api_key_env="ALPHA_VANTAGE_API_KEY", requests_per_minute=4.0),
    }


class Bars(SettingsModel):
    enabled: bool = True
    chunk_days: int = Field(default=7, ge=1, le=365)


class Options(SettingsModel):
    enabled: bool = False
    underlyings: list[str] = Field(default_factory=list)
    max_dte: int = Field(default=90, ge=1, le=1095)
    strike_band: float | None = Field(default=None, gt=0, le=10)
    include_next_session: bool = True
    exclude_nonstandard: bool = True

    @field_validator("underlyings")
    @classmethod
    def symbols(cls, values):
        return validate_symbols(values)


class Fundamentals(SettingsModel):
    enabled: bool = True
    history_years: int = Field(default=5, ge=1, le=30)
    symbol_ciks: dict[str, str] = Field(default_factory=dict)
    profiles: bool = True
    corporate_actions: bool = True
    earnings: bool = False
    evidence_file: str | None = None

    @field_validator("symbol_ciks")
    @classmethod
    def valid_ciks(cls, value):
        validate_symbols(list(value))
        if any(not re.fullmatch(r"\d{1,10}", cik) for cik in value.values()):
            raise ValueError("CIKs must be digit strings of at most ten characters")
        return value


class Macro(SettingsModel):
    enabled: bool = True
    series: dict[str, str] = Field(default_factory=lambda: {
        "y3m": "DGS3MO", "y2": "DGS2", "y10": "DGS10", "y30": "DGS30",
        "dollar": "DTWEXBGS", "nasdaq": "NASDAQCOM",
        "vix": "VIXCLS", "wti": "DCOILWTICO", "brent": "DCOILBRENTEU", "natgas": "DHHNGSP",
    })
    proxies: dict[str, str] = Field(default_factory=lambda: {
        "vixy": "VIXY", "uup": "UUP", "uso": "USO", "gld": "GLD", "slv": "SLV",
        "ibit": "IBIT", "spy": "SPY", "qqq": "QQQ", "dia": "DIA",
    })
    btc: bool = False

    @field_validator("series", "proxies")
    @classmethod
    def safe_mapping(cls, value):
        if any(not re.fullmatch(r"[a-z][a-z0-9_]*", name) for name in value):
            raise ValueError("macro output names must be lowercase identifiers")
        return value


NEWS_LLM_ENV = {"base_url": "NEWS_LLM_BASE_URL", "model": "NEWS_LLM_MODEL"}


class Classification(SettingsModel):
    method: Literal["rules", "llm"] = "rules"
    # Custom recipes can pin these fields. The bundled recipes read them at download time.
    model: str = ""
    base_url: str = ""
    api_key_env: str = "NEWS_LLM_API_KEY"
    batch_size: int = Field(default=20, ge=1, le=100)
    temperature: float = Field(default=0.0, ge=0, le=2)
    max_tokens: int = Field(default=4096, ge=256)

    @model_validator(mode="after")
    def llm_parameters(self):
        Provider.env_name(self.api_key_env)
        if self.base_url:
            Provider.url_safe(self.base_url)
        if self.method == "llm" and not self.api_key_env:
            raise ValueError("news classification.api_key_env is required for LLM labels")
        return self


def resolve_news_classification(news: dict) -> dict:
    """Resolve the classifier once per download, leaving the offline recipe unchanged."""
    config = news["classification"]
    if not news["enabled"] or config["method"] != "llm":
        return config

    resolved = config.copy()
    for field, variable in NEWS_LLM_ENV.items():
        value = config[field].strip() or os.environ.get(variable, "").strip()
        if not value:
            raise AcquisitionError(f"missing news classification setting: {variable}")
        resolved[field] = value
    try:
        url = Provider.url_safe(resolved["base_url"])
    except ValueError:
        raise AcquisitionError("NEWS_LLM_BASE_URL must be an HTTP(S) base URL without "
                               "credentials, query or fragment") from None
    if url.endswith("/chat/completions"):
        raise AcquisitionError("Remove /chat/completions from NEWS_LLM_BASE_URL")
    resolved["base_url"] = url
    return resolved


class News(SettingsModel):
    enabled: bool = True
    providers: list[Literal["massive", "alpaca", "finnhub"]] = Field(default_factory=lambda: ["massive"])
    chunk_days: int = Field(default=1, ge=1, le=31)
    include_content: bool = False
    availability_lag_seconds: int = Field(default=0, ge=0)
    timestamp_correction_seconds: dict[str, int] = Field(default_factory=dict)
    classification: Classification = Field(default_factory=Classification)

    @model_validator(mode="after")
    def sources(self):
        if self.enabled and not {"massive", "alpaca"}.intersection(self.providers):
            raise ValueError("news requires massive or alpaca for market-wide history")
        if len(set(self.providers)) != len(self.providers):
            raise ValueError("news providers must be unique")
        if set(self.timestamp_correction_seconds) - {"massive", "alpaca", "finnhub"}:
            raise ValueError("timestamp correction contains an unknown provider")
        if any(value < 0 for value in self.timestamp_correction_seconds.values()):
            raise ValueError("timestamp corrections must be nonnegative")
        if "finnhub" in self.providers:
            self.timestamp_correction_seconds.setdefault("finnhub", FINNHUB_BENZINGA_SECONDS)
        return self


def news_corrections(news: dict) -> dict:
    """Report the publisher scope of the configured corrections in acquisition metadata."""
    return {provider: {"benzinga": seconds} if provider == "finnhub" else seconds
            for provider, seconds in news["timestamp_correction_seconds"].items()
            if news["enabled"] and provider in news["providers"]}


class Validation(SettingsModel):
    allow_empty_symbols: list[str] = Field(default_factory=list)
    require_regular_coverage: list[str] = Field(default_factory=list)
    max_gap_minutes: int = Field(default=120, ge=1)
    min_regular_coverage: float = Field(default=0.90, ge=0, le=1)


class DownloadSettings(SettingsModel):
    dataset: Dataset
    workers: int = Field(default=4, ge=1, le=32)
    http: HTTP = Field(default_factory=HTTP)
    providers: dict[str, Provider] = Field(default_factory=provider_defaults)
    bars: Bars = Field(default_factory=Bars)
    options: Options = Field(default_factory=Options)
    fundamentals: Fundamentals = Field(default_factory=Fundamentals)
    macro: Macro = Field(default_factory=Macro)
    news: News = Field(default_factory=News)
    validation: Validation = Field(default_factory=Validation)

    @model_validator(mode="after")
    def supported(self):
        unknown = set(self.providers) - set(provider_defaults())
        if unknown:
            raise ValueError("unsupported data providers: " + ", ".join(sorted(unknown)))
        if self.options.enabled and not self.options.underlyings:
            raise ValueError("options.enabled requires an explicit underlyings list")
        if self.options.enabled and not self.bars.enabled:
            raise ValueError("options require underlying equity bars")
        if self.options.enabled:
            # The downloader also supports custom stocks outside the bundled
            # catalog. Apply its classifications wherever the ticker is known.
            requested = set(self.options.underlyings)
            if requested - set(self.dataset.universe):
                raise ValueError("option underlyings must belong to dataset.universe")
            known = requested.intersection(DEFAULT_CATALOG.symbols())
            if known - DEFAULT_CATALOG.option_underlyings(self.dataset.universe):
                raise ValueError("option underlyings must be stocks")
        validate_symbols(self.validation.allow_empty_symbols)
        strict = set(self.validation.require_regular_coverage)
        if strict - set(self.dataset.universe) or (strict and not self.bars.enabled):
            raise ValueError("require_regular_coverage needs symbols in the enabled bars universe")
        if strict.intersection(self.validation.allow_empty_symbols):
            raise ValueError("a symbol cannot require regular coverage and allow empty bars")
        validate_symbols(list(self.macro.proxies.values()))
        return self


def load_settings(path: str | Path, *, dataset_overrides: dict | None = None) -> dict:
    try:
        raw = yaml.safe_load(Path(path).read_text())
        if not isinstance(raw, dict):
            raise AcquisitionError("download YAML must contain a mapping")
        if dataset_overrides:
            dataset = raw.get("dataset", {})
            if not isinstance(dataset, dict):
                raise AcquisitionError("dataset must contain a mapping")
            raw["dataset"] = {**dataset, **dataset_overrides}
        if "providers" in raw:
            defaults = {k: v.model_dump() for k, v in provider_defaults().items()}
            for key, overrides in raw["providers"].items():
                if not isinstance(overrides, dict):
                    raise AcquisitionError("each provider must contain a mapping")
                defaults[key] = {**defaults.get(key, {}), **overrides}
            raw["providers"] = defaults
        settings = DownloadSettings.model_validate(raw).model_dump(mode="json")
        # Keep existing request and task fingerprints for recipes without this policy.
        if not settings["validation"]["require_regular_coverage"]:
            del settings["validation"]["require_regular_coverage"]
        evidence = settings["fundamentals"]["evidence_file"]
        if evidence:
            settings["fundamentals"]["evidence_file"] = str((Path(path).resolve().parent / evidence).resolve())
        return settings
    except AcquisitionError:
        raise
    except Exception as exc:
        # Pydantic exception strings include raw input; never echo potential secrets.
        from pydantic import ValidationError
        if isinstance(exc, ValidationError):
            fields = ", ".join(".".join(str(x) for x in e["loc"]) or "settings"
                               for e in exc.errors(include_input=False))
            raise AcquisitionError("invalid download configuration at: " + fields) from None
        raise AcquisitionError("cannot load download YAML (" + type(exc).__name__ + ")") from None
