"""Atomic, best-effort JSON storage for paper-market caches."""
import json
from pathlib import Path
from urllib.parse import quote

from sortinostreet.data.store import atomic_json


def cache_component(value: str) -> str:
    name = quote(value, safe="")
    return name.replace(".", "%2E") if name in (".", "..") else name


def read_entry(path: Path) -> dict:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def write_entry(path: Path, record: dict) -> None:
    try:
        atomic_json(path, record)
    except (OSError, TypeError, ValueError):
        # A cache failure must leave the freshly fetched response usable.
        pass
