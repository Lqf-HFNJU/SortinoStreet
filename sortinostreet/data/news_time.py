"""Publication times shared by historical and live company news."""
from __future__ import annotations

from datetime import datetime, timezone

# Finnhub /company-news dated Benzinga stories four hours earlier than matching
# Alpaca stories and official releases in both EST and EDT. Other publishers
# (including Yahoo) aligned with releases. Apply a fixed offset before filtering.
FINNHUB_BENZINGA_SECONDS = 4 * 60 * 60


def finnhub_company_correction(source: str | None, seconds: int | None = None) -> int:
    if (source or "").strip().casefold() != "benzinga":
        return 0
    return FINNHUB_BENZINGA_SECONDS if seconds is None else seconds


def as_utc(when: datetime) -> datetime:
    return when.astimezone(timezone.utc) if when.tzinfo else when.replace(tzinfo=timezone.utc)
