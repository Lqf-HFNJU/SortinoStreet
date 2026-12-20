"""Atomic artifacts and per-task receipts shared by all acquisition stages."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading

from sortinostreet.data import news_time
from sortinostreet.markets import us_equity_hours

from .errors import AcquisitionError
from .settings import resolve_news_classification
from .transport import JsonClient, atomic_json, fingerprint, redact


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


@dataclass(frozen=True)
class Artifact:
    path: str
    rows: int
    sha256: str
    bytes: int


class BuildContext:
    def __init__(self, settings, sessions, *, force=False, client_factory=JsonClient):
        self.settings, self.sessions, self.force = settings, sessions, force
        # Only the macro label cache depends on the resolved model and endpoint.
        self.news_classification = resolve_news_classification(settings["news"])
        self.root = (Path(settings["dataset"]["root"]) / settings["dataset"]["name"]).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.start = min(settings["dataset"]["start"], sessions[0]["date"])
        self.end = settings["dataset"]["end"]
        self._client_factory, self._clients = client_factory, {}
        self._lock = threading.RLock()
        self._active = threading.local()
        self.receipts, self.observations, self.written = {}, [], set()
        self._tasks_in_flight = set()
        package = Path(__file__).parent
        sources = {str(p.relative_to(package)): sha256_file(p) for p in package.rglob("*.py")}
        # Shared time rules also determine which records belong to a chunk.
        sources["markets/us_equity_hours.py"] = sha256_file(Path(us_equity_hours.__file__))
        sources["data/news_time.py"] = sha256_file(Path(news_time.__file__))
        self.code_sha256 = fingerprint(sources)
        self.settings_sha256 = fingerprint(settings)

    def _path(self, relative):
        value = Path(relative)
        if value.is_absolute():
            raise AcquisitionError("artifact paths must be relative to the dataset")
        target = (self.root / value).resolve()
        if not target.is_relative_to(self.root) or target == self.root:
            raise AcquisitionError("artifact path escapes dataset")
        return target

    def _artifact(self, path, rows):
        relative = str(path.relative_to(self.root))
        with self._lock:
            self.written.add(relative)
        return Artifact(relative, int(rows), sha256_file(path), path.stat().st_size)

    def write_frame(self, relative_path, dataframe, *, index=True):
        path = self._path(relative_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
        os.close(fd)
        try:
            dataframe.to_parquet(temporary, index=index)
            import pyarrow.parquet as pq
            if pq.read_metadata(temporary).num_rows != len(dataframe):
                raise AcquisitionError("parquet row count does not match input")
            with open(temporary, "rb") as stream:
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return self._artifact(path, len(dataframe))

    def write_json(self, relative_path, value):
        path = self._path(relative_path)
        atomic_json(path, self._redact(value))
        return self._artifact(path, len(value) if isinstance(value, list) else 1)

    def write_jsonl(self, relative_path, rows):
        path = self._path(relative_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
        count = 0
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                for row in rows:
                    stream.write(json.dumps(self._redact(row), ensure_ascii=False,
                                            allow_nan=False, default=str) + "\n")
                    count += 1
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return self._artifact(path, count)

    def load_frame(self, relative):
        import pandas as pd
        path = self._path(relative)
        return pd.read_parquet(path) if path.exists() else None

    def load_jsonl(self, relative):
        path = self._path(relative)
        if not path.exists():
            return []
        with path.open() as stream:
            return [json.loads(line) for line in stream if line.strip()]

    def _redact(self, value):
        secrets = tuple(secret for client in list(self._clients.values())
                        for secret in getattr(client, "secrets", ()))
        return redact(value, secrets)

    def note(self, kind, detail):
        with self._lock:
            observation = self._redact({"kind": kind, **detail})
            self.observations.append(observation)
            if getattr(self._active, "notes", None) is not None:
                self._active.notes.append(observation)

    def run(self, task_id, provider, request, action, *, required=True):
        request = self._redact(request)
        identity = {"task": task_id, "provider": provider, "request": request,
                    "code_sha256": self.code_sha256, "settings_sha256": self.settings_sha256}
        key = fingerprint(identity)
        receipt_path = self.root / ".download" / "tasks" / (key + ".json")
        with self._lock:
            if key in self._tasks_in_flight:
                raise AcquisitionError("duplicate concurrent task: " + task_id)
            self._tasks_in_flight.add(key)
        try:
            if not self.force and receipt_path.exists():
                try:
                    saved = json.loads(receipt_path.read_text())
                    if saved.get("identity") == identity and saved.get("status") in {"complete", "empty"}:
                        artifacts = [Artifact(**item) for item in saved["artifacts"]]
                        intact = all(self._path(a.path).is_file() and
                                     self._path(a.path).stat().st_size == a.bytes and
                                     sha256_file(self._path(a.path)) == a.sha256 for a in artifacts)
                        if intact:
                            saved["resumed"] = True
                            with self._lock:
                                self.receipts[task_id] = saved
                                self.observations.extend(saved.get("observations", []))
                            return artifacts
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            receipt = {"identity": identity, "required": required, "status": "running",
                       "started_at": datetime.now(timezone.utc).isoformat(), "artifacts": []}
            atomic_json(receipt_path, receipt)
            previous_notes = getattr(self._active, "notes", None)
            self._active.notes = []
            for client in list(self._clients.values()):
                if hasattr(client, "start_task"):
                    client.start_task()
            try:
                artifacts = action()
                if not isinstance(artifacts, list) or not all(isinstance(a, Artifact) for a in artifacts):
                    raise AcquisitionError("task did not return artifact records: " + task_id)
                for artifact in artifacts:
                    if sha256_file(self._path(artifact.path)) != artifact.sha256:
                        raise AcquisitionError("task output changed before receipt completion")
                receipt.update(status="complete" if any(a.rows for a in artifacts) else "empty",
                               artifacts=[asdict(a) for a in artifacts])
            except Exception as exc:
                receipt.update(status="failed", error=self._redact(str(exc))
                               if isinstance(exc, (AcquisitionError, ValueError, KeyError)) else type(exc).__name__)
            finally:
                receipt["observations"] = self._active.notes
                self._active.notes = previous_notes
                for client in list(self._clients.values()):
                    if hasattr(client, "finish_task"):
                        client.finish_task(receipt["status"] != "failed")
            receipt["finished_at"] = datetime.now(timezone.utc).isoformat()
            atomic_json(receipt_path, receipt)
            with self._lock:
                self.receipts[task_id] = receipt
            return artifacts if receipt["status"] != "failed" else None
        finally:
            with self._lock:
                self._tasks_in_flight.discard(key)

    def parallel(self, function, iterable):
        with ThreadPoolExecutor(max_workers=self.settings["workers"]) as executor:
            return list(executor.map(function, iterable))

    def client(self, provider):
        with self._lock:
            if provider in self._clients:
                return self._clients[provider]
            info = dict(self.settings["providers"].get(provider, {}))
            if provider == "news_llm":
                info = self.news_classification
            if not info:
                raise AcquisitionError("unsupported client: " + provider)
            auth, headers = {}, {}
            key = os.environ.get(info.get("api_key_env", ""), "")
            key = key or os.environ.get(info.get("fallback_key_env", ""), "")
            if provider == "news_llm":
                key = key.strip()
            if info.get("api_key_env") and not key:
                alternatives = info["api_key_env"] + (" or " + info["fallback_key_env"]
                                                     if info.get("fallback_key_env") else "")
                raise AcquisitionError("missing credential environment variable: " + alternatives)
            if provider == "massive":
                auth["apiKey"] = key
            elif provider == "fred":
                auth["api_key"] = key
            elif provider == "finnhub":
                auth["token"] = key
            elif provider == "alpha_vantage":
                auth["apikey"] = key
            elif provider == "news_llm":
                headers["Authorization"] = "Bearer " + key
            elif provider == "alpaca":
                secret = os.environ.get(info["secret_key_env"], "")
                if not secret:
                    raise AcquisitionError("missing credential environment variable: " + info["secret_key_env"])
                headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
            elif provider == "sec":
                agent = os.environ.get(info["user_agent_env"], "")
                if not agent or "@" not in agent or "\n" in agent or "\r" in agent:
                    raise AcquisitionError("SEC_USER_AGENT must identify an application and contact email")
                headers["User-Agent"] = agent
            http = dict(self.settings["http"])
            http["requests_per_minute"] = info.get("requests_per_minute") or http["requests_per_minute"]
            client = self._client_factory(provider, info["base_url"],
                cache=self.root / ".download" / "http" / self.settings_sha256,
                headers=headers, auth_params=auth, force=self.force, **http)
            self._clients[provider] = client
            return client


class DatasetLock:
    """Process-owned advisory lock; stale lock files do not block recovery."""
    def __init__(self, root):
        self.path, self.stream = Path(root) / ".download" / "lock", None

    def __enter__(self):
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open("a+")
        try:
            fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.stream.close()
            raise AcquisitionError("another downloader holds this dataset lock") from None
        self.stream.seek(0)
        self.stream.truncate()
        self.stream.write(str(os.getpid()) + "\n")
        self.stream.flush()
        return self

    def __exit__(self, *_):
        import fcntl
        fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        self.stream.close()
