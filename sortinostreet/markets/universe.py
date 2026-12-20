"""Instrument metadata for the default universe and custom universe files."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from sortinostreet.resources import resource_path

_DATA_PATH = resource_path("config", "universe_data.yaml")


def _parse(raw: dict) -> tuple[dict, dict]:
    stocks: dict = {}
    for sym, meta in (raw.get("stocks") or {}).items():
        etfs = [tuple(e) for e in (meta.get("etfs") or [])]
        stocks[sym] = {"name": meta.get("name"), "sector": meta.get("sector"), "etfs": etfs}
    sector = {t: tuple(v) for t, v in (raw.get("sector_etfs") or {}).items()}
    return stocks, sector


@dataclass(frozen=True)
class InstrumentCatalog:
    stocks: dict
    sector_etfs: dict

    def symbols(self) -> list[str]:
        syms = set(self.stocks) | set(self.sector_etfs)
        for meta in self.stocks.values():
            syms.update(t for (t, *_) in meta["etfs"])
        return sorted(syms)

    def option_underlyings(self, universe: list[str]) -> set[str]:
        """Options cover only stocks included in the active basket."""
        return self.stocks.keys() & {s.upper() for s in universe}


def load_catalog(path: str | Path) -> InstrumentCatalog:
    requested = Path(path)
    if requested == Path("config/universe_data.yaml") and not requested.exists():
        requested = _DATA_PATH
    return InstrumentCatalog(*_parse(yaml.safe_load(requested.read_text(encoding="utf-8"))))


DEFAULT_CATALOG = load_catalog(_DATA_PATH)
STOCKS, SECTOR_ETFS = DEFAULT_CATALOG.stocks, DEFAULT_CATALOG.sector_etfs


def single_stock_etfs(symbol: str, catalog: InstrumentCatalog = DEFAULT_CATALOG) -> list[tuple]:
    """Return (ticker, leverage, direction, name) for each associated ETF."""
    m = catalog.stocks.get(symbol.upper())
    return list(m["etfs"]) if m else []


def all_symbols() -> list[str]:
    """The default tradable universe includes stocks and ETFs."""
    return DEFAULT_CATALOG.symbols()


def asset_meta(symbol: str) -> dict | None:
    """Return instrument metadata and inferred shortability, or None if unknown.

    Shortability is inferred from instrument type rather than daily borrow data:
    ordinary stocks and unleveraged long ETFs differ from leveraged, inverse,
    and income ETFs. Responses label this inference explicitly."""
    sym = (symbol or "").upper()
    if sym in STOCKS:
        return {"symbol": sym, "kind": "stock", "leverage": "1x", "direction": "long",
                "shortable": True, "shortable_basis": "inferred: ordinary common stock"}
    meta = SECTOR_ETFS.get(sym)
    if meta:
        lev, direction, tracks, name = meta
        kind, extra = "sector_etf", {"tracks": tracks}
    else:
        for stock, m in STOCKS.items():
            hit = next((e for e in m["etfs"] if e[0] == sym), None)
            if hit:
                _t, lev, direction, name = hit
                kind, extra = "single_stock_etf", {"underlying": stock}
                break
        else:
            return None
    leveraged = lev not in ("1x", "", None)
    inverse = direction in ("short", "income")
    ok = not (leveraged or inverse)
    why = ("inferred: 1x long ETF, ordinary borrow" if ok else
           f"inferred: {lev} {direction} ETF — leveraged/inverse/income ETFs are usually not "
           f"borrowable, so a SHORT here may be rejected")
    return {"symbol": sym, "kind": kind, "leverage": lev, "direction": direction, "name": name,
            "shortable": ok, "shortable_basis": why, **extra}


def symbols_from_file(path: str | Path) -> list[str]:
    """Expand a universe file into its full tradable ticker list."""
    return load_catalog(path).symbols()
