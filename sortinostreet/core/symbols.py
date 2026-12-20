"""Symbol conventions shared by order entry, accounting and evaluation."""
import re


# Compact OCC root, YYMMDD, call/put and eight strike digits.
OCC_SYMBOL = re.compile(r"(?:O:)?[A-Z0-9.]{1,6}[0-9]{6}[CP][0-9]{8}")


def normalize_symbol(symbol: str) -> str:
    """Use the internal O: prefix for contracts, including bare broker symbols."""
    symbol = (symbol or "").strip().upper()
    if not symbol.startswith("O:") and OCC_SYMBOL.fullmatch(symbol):
        return "O:" + symbol
    return symbol


def option_underlying(symbol: str) -> str | None:
    """Return the root preceding the fixed-width expiry, right and strike."""
    symbol = normalize_symbol(symbol)
    return symbol[2:-15] if OCC_SYMBOL.fullmatch(symbol) else None
