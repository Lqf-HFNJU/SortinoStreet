"""Bounded, rate-limited JSON requests with credential-free disk receipts."""
from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
from pathlib import Path
import threading
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests

from sortinostreet.data.store import atomic_json
from .errors import AcquisitionError

SECRET_FIELDS = {"apikey", "api_key", "token", "access_token", "authorization",
                 "secret", "password", "apca-api-key-id", "apca-api-secret-key"}


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str,
                                    separators=(",", ":")).encode()).hexdigest()


def redact(value, secrets=()):
    if isinstance(value, dict):
        return {k: redact(v, secrets) for k, v in value.items()
                if str(k).lower() not in SECRET_FIELDS}
    if isinstance(value, (list, tuple)):
        return [redact(v, secrets) for v in value]
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[redacted]")
        if value.startswith(("https://", "http://")):
            parsed = urlsplit(value)
            pairs = parse_qsl(parsed.query, keep_blank_values=True)
            query = [(k, v) for k, v in pairs if k.lower() not in SECRET_FIELDS]
            # Preserve article URLs and summaries that start with a link.
            # Re-encoding an unchanged query can also alter a pagination cursor.
            fragment = parsed.fragment.replace("?", "&")
            private_fragment = any(k.lower() in SECRET_FIELDS for k, _ in parse_qsl(fragment))
            if len(query) == len(pairs) and not private_fragment:
                return value
            value = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), ""))
        return value
    return value


class JsonClient:
    def __init__(self, provider: str, base_url: str, *, cache: Path,
                 headers=None, auth_params=None, timeout_seconds=30,
                 retries=4, backoff_seconds=1, requests_per_minute=120,
                 force=False, session_factory=requests.Session):
        self.provider, self.base_url, self.cache = provider, base_url.rstrip("/"), Path(cache)
        self.headers, self.auth_params = dict(headers or {}), dict(auth_params or {})
        self.timeout, self.retries = timeout_seconds, retries
        self.backoff, self.interval = backoff_seconds, 60.0 / requests_per_minute
        self.force = force
        secret_values = [str(v) for v in [*self.headers.values(), *self.auth_params.values()] if v]
        secret_values += [value.removeprefix("Bearer ") for value in secret_values
                          if value.startswith("Bearer ")]
        self.secrets = tuple(secret_values)
        self._local, self._factory = threading.local(), session_factory
        self._rate_lock, self._next_time = threading.Lock(), 0.0
        self._fatal_status = None

    def _session(self):
        if not hasattr(self._local, "session"):
            self._local.session = self._factory()
        return self._local.session

    def start_task(self):
        self._local.touched = set()

    def finish_task(self, success):
        # A syntactically valid 200 can still fail a collector's schema checks.
        # Such responses must not trap every future resume in the same bad cache.
        if not success:
            for path in getattr(self._local, "touched", ()):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        self._local.touched = set()

    def _url(self, path):
        if path.startswith(("http://", "https://")):
            url = path
        else:
            # Relative API routes preserve a configured /api/v1 or /v1 prefix.
            url = self.base_url + "/" + path.lstrip("/")
        original, candidate = urlsplit(self.base_url), urlsplit(url)
        if (original.scheme, original.netloc) != (candidate.scheme, candidate.netloc):
            raise AcquisitionError(self.provider + ": cross-origin pagination refused")
        if candidate.username or candidate.password or candidate.fragment:
            raise AcquisitionError(self.provider + ": invalid request URL")
        return redact(url)

    def _wait(self):
        with self._rate_lock:
            now = time.monotonic()
            delay = max(0.0, self._next_time - now)
            self._next_time = max(now, self._next_time) + self.interval
        if delay:
            time.sleep(delay)

    def _retry_delay(self, attempt, response=None):
        delay = self.backoff * (2 ** attempt)
        if response is not None:
            value = response.headers.get("Retry-After", "")
            try:
                delay = max(delay, float(value))
            except (ValueError, TypeError):
                try:
                    when = parsedate_to_datetime(value)
                    delay = max(delay, (when - datetime.now(timezone.utc)).total_seconds())
                except (ValueError, TypeError, OverflowError):
                    pass
        time.sleep(min(60.0, max(0.0, delay)))

    def get(self, path, params=None):
        return self._request("GET", path, params=params)

    def post(self, path, *, json):
        return self._request("POST", path, payload=json)

    def _request(self, method, path, params=None, payload=None):
        url = self._url(path)
        clean_params = redact(dict(params or {}))
        identity = {"provider": self.provider, "method": method, "url": url,
                    "params": clean_params}
        cache_path = self.cache / self.provider / (fingerprint(identity) + ".json")
        if method == "GET":
            if not hasattr(self._local, "touched"):
                self._local.touched = set()
            self._local.touched.add(cache_path)
        if method == "GET" and not self.force and cache_path.exists():
            try:
                saved = json.loads(cache_path.read_text())
                if saved["request"] == identity and saved["sha256"] == fingerprint(saved["data"]):
                    return saved["data"]
            except (OSError, KeyError, ValueError, TypeError):
                pass
        if self._fatal_status:
            raise AcquisitionError(f"{self.provider}: HTTP {self._fatal_status}; credentials or plan required")
        actual_params = {**clean_params, **self.auth_params}
        for attempt in range(self.retries + 1):
            self._wait()
            response = None
            try:
                response = self._session().request(method, url, params=actual_params or None,
                    json=payload if method == "POST" else None, headers=self.headers,
                    timeout=self.timeout, allow_redirects=False)
                status = response.status_code
                if status in {401, 403}:
                    # A plan can permit stock bars but deny options on the same host.
                    if status == 401:
                        self._fatal_status = status
                    raise AcquisitionError(f"{self.provider}: HTTP {status}; credentials or plan required")
                if status in {408, 429, 500, 502, 503, 504} and attempt < self.retries:
                    self._retry_delay(attempt, response)
                    continue
                if not 200 <= status < 300:
                    raise AcquisitionError(f"{self.provider}: HTTP {status}; request incomplete")
                try:
                    data = response.json()
                except (ValueError, requests.exceptions.JSONDecodeError):
                    raise AcquisitionError(self.provider + ": response is not valid JSON") from None
                if not isinstance(data, (dict, list)):
                    raise AcquisitionError(self.provider + ": response has unexpected JSON shape")
                if data == {}:
                    raise AcquisitionError(self.provider + ": empty JSON object is not a completion receipt")
                if isinstance(data, dict):
                    api_error = any(data.get(k) for k in
                                    ("error", "error_message", "Error Message", "Note", "Information"))
                    api_error |= str(data.get("status", "")).upper() in {"ERROR", "NOT_AUTHORIZED"}
                    if api_error:
                        raise AcquisitionError(self.provider + ": API error payload; request incomplete")
                clean_data = redact(data, self.secrets)
                if method == "GET":
                    atomic_json(cache_path, {"request": identity, "data": clean_data,
                        "sha256": fingerprint(clean_data),
                        "retrieved_at": datetime.now(timezone.utc).isoformat()})
                return clean_data
            except (requests.RequestException, TimeoutError, ConnectionError) as exc:
                if attempt == self.retries:
                    raise AcquisitionError(self.provider + ": transport " + type(exc).__name__ +
                                           "; retries exhausted") from None
                self._retry_delay(attempt)
            finally:
                if response is not None:
                    response.close()
        raise AcquisitionError(self.provider + ": request incomplete")

    def pages(self, path, params=None, items_key="results"):
        seen = set()
        while path:
            marker = fingerprint({"url": self._url(path), "params": params or {}})
            if marker in seen:
                raise AcquisitionError(self.provider + ": repeated pagination cursor")
            seen.add(marker)
            page = self.get(path, params=params)
            if not isinstance(page, dict):
                raise AcquisitionError(self.provider + ": invalid paginated result")
            if items_key not in page:
                zero = any(page.get(key) == 0 for key in ("resultsCount", "count", "queryCount"))
                if str(page.get("status", "")).upper() != "OK" or not zero or page.get("next_url"):
                    raise AcquisitionError(self.provider + ": missing paginated result records")
            elif not isinstance(page[items_key], list):
                raise AcquisitionError(self.provider + ": invalid paginated result")
            for item in page.get(items_key, []):
                if not isinstance(item, dict):
                    raise AcquisitionError(self.provider + ": invalid result record")
                yield item
            path, params = page.get("next_url"), None
            if path is not None and not isinstance(path, str):
                raise AcquisitionError(self.provider + ": invalid pagination URL")
