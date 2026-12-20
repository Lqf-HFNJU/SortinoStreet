"""Store layout + read/write helpers — the single source of truth for where backtest
data lives on disk. Both the downloader (writes) and OfflineMarketData (reads) import
this so the path scheme can't drift between them.

Bars and macro observations are time series. News JSONL rows have published_at
and available_at timestamps. Financial filings are stored in Parquet by filing date.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(value, out, ensure_ascii=False, indent=2, allow_nan=False, default=str)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class Store:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    # ── paths ──────────────────────────────────────────────────────────────
    def bars(self, symbol: str, timeframe: str) -> Path:
        return self.root / "bars" / symbol / f"{timeframe}.parquet"

    def fundamentals(self, symbol: str) -> Path:
        return self.root / "fundamentals" / f"{symbol}.parquet"

    def earnings_dates(self, symbol: str) -> Path:
        """Store earnings announcements separately from SEC filings.

        The calendar contains dates and publication evidence. Financial values
        become visible through the statements feed at the filing cutoff.
        """
        return self.root / "fundamentals" / f"{symbol}_earnings.parquet"

    def profile(self, symbol: str) -> Path:
        return self.root / "profile" / f"{symbol}.parquet"

    def corp_actions(self, symbol: str, kind: str) -> Path:
        return self.root / "corp_actions" / f"{symbol}_{kind}.parquet"

    def option_contracts(self, underlying: str) -> Path:
        return self.root / "options" / f"{underlying}_contracts.parquet"

    def option_bars(self, occ: str) -> Path:
        return self.root / "options" / "bars" / f"{occ}.parquet"

    def macro(self, series: str) -> Path:
        return self.root / "macro" / f"{series}.parquet"

    def news(self, symbol: str | None) -> Path:
        return self.root / "news" / (f"{symbol}.jsonl" if symbol else "macro.jsonl")

    @property
    def manifest_path(self) -> Path:
        return self.root / "manifest.json"

    # ── parquet (time series / long tables) ──────────────────────────────────
    def write_df(self, path: Path, df) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(path)

    def read_df(self, path: Path):
        import pandas as pd
        if not path.exists():
            return None
        return pd.read_parquet(path)

    # ── jsonl (news) ─────────────────────────────────────────────────────────
    def write_jsonl(self, path: Path, rows: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            for r in rows:
                f.write(json.dumps(r, default=str) + "\n")

    def read_jsonl(self, path: Path) -> list[dict]:
        if not path.exists():
            return []
        with path.open(encoding="utf-8") as stream:
            return [json.loads(line) for line in stream if line.strip()]

    # ── manifest ─────────────────────────────────────────────────────────────
    def write_manifest(self, m: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.manifest_path.write_text(json.dumps(m, indent=2, default=str))

    def read_manifest(self) -> dict | None:
        if not self.manifest_path.exists():
            return None
        return json.loads(self.manifest_path.read_text())


def list_datasets(root: str | Path = "datasets") -> list[dict]:
    """Available datasets under `root` — name + manifest summary, for discovery."""
    root = Path(root)
    if not root.exists():
        return []
    out = []
    for d in sorted(root.iterdir()):
        m = Store(d).read_manifest()
        if m:
            out.append({"name": d.name, "start": m.get("start"), "end": m.get("end"),
                        "frequency": m.get("frequency"), "universe": m.get("universe", []),
                        "n_files": len(m.get("files", {}))})
    return out
