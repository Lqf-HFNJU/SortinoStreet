"""SEC companyfacts and the complete submissions index for identified issuers."""
from __future__ import annotations

import re

from sortinostreet.data.acquisition.financials import normalize_companyfacts


def submission_rows(payload: dict) -> list[dict]:
    """Expand SEC's column-oriented index, rejecting truncated columns."""
    table = payload.get("filings", {}).get("recent", payload)
    required = ("accessionNumber", "filingDate", "reportDate", "form")
    if any(not isinstance(table.get(k), list) for k in required):
        raise ValueError("SEC submissions response is missing its filing index")
    size = len(table["accessionNumber"])
    columns = {key: values for key, values in table.items() if isinstance(values, list)}
    if any(len(values) != size for values in columns.values()):
        raise ValueError("SEC submissions columns have inconsistent lengths")
    return [{key: values[index] for key, values in columns.items()} for index in range(size)]


def fetch_company(client, cik: str, *, start: str, end: str, reviewed_periods=None):
    cik = str(cik).zfill(10)
    if not re.fullmatch(r"\d{10}", cik):
        raise ValueError("CIK must contain at most ten decimal digits")
    payload = client.get(f"/api/xbrl/companyfacts/CIK{cik}.json")
    if not isinstance(payload, dict) or str(payload.get("cik", "")).zfill(10) != cik:
        raise ValueError("SEC companyfacts issuer identity mismatch")
    index = client.get(f"/submissions/CIK{cik}.json")
    if not isinstance(index, dict) or str(index.get("cik", "")).zfill(10) != cik:
        raise ValueError("SEC submissions issuer identity mismatch")
    rows = submission_rows(index)
    archives = index.get("filings", {}).get("files", [])
    seen = set()
    for archive in archives:
        name = archive.get("name", "")
        if not re.fullmatch(r"CIK\d{10}-submissions-\d+\.json", name) or not name.startswith(f"CIK{cik}-"):
            raise ValueError("invalid SEC historical submissions filename")
        if name in seen:
            raise ValueError("duplicate SEC submissions archive")
        seen.add(name)
        # Get every referenced archive: date metadata must not hide a comparative
        # source filing requested explicitly by a reviewed period declaration.
        rows.extend(submission_rows(client.get(f"/submissions/{name}")))
    unique = {}
    for row in rows:
        accession = row["accessionNumber"]
        previous = unique.get(accession)
        if previous is not None and previous != row:
            raise ValueError("SEC recent and archived submissions disagree")
        unique[accession] = row
    frame, audit = normalize_companyfacts(payload, list(unique.values()), start=start, end=end,
                                         reviewed_periods=reviewed_periods)
    audit["submissions_archives"] = sorted(seen)
    return frame, audit
