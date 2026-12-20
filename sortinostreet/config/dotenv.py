"""Load provider credentials and connection settings from .env at startup.

Use one KEY=VALUE pair per line, with optional surrounding quotes, blank lines
and '#' comments. Exported variables take precedence by default.
"""
from __future__ import annotations

import os
from pathlib import Path


def load_env_file(path: str | Path = ".env", *, override: bool = False) -> int:
    """Load KEY=VALUE pairs from `path` into os.environ. Returns count loaded.
    No-op if the file is absent. Real env vars take precedence unless override."""
    p = Path(path)
    if not p.exists():
        return 0
    loaded = 0
    for raw in p.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip().strip('"').strip("'")
        if not key:
            continue
        if override or key not in os.environ:
            os.environ[key] = val
            loaded += 1
    return loaded
