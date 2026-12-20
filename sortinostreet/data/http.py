"""Bounded transport retries for read-only Alpaca requests."""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger(__name__)


class ReadRetrySession(requests.Session):
    """Retry disconnected/timed-out GETs; never replay an order mutation.

    HTTP status retries remain the SDK's responsibility. The SDK otherwise sends
    requests with no timeout and lets a transient disconnect terminate a run.
    """

    def request(self, method, url, **kwargs):
        if method.upper() != "GET":
            return super().request(method, url, **kwargs)
        kwargs.setdefault("timeout", (5, 20))
        for attempt in range(3):
            try:
                return super().request(method, url, **kwargs)
            except (requests.ConnectionError, requests.Timeout,
                    requests.exceptions.ChunkedEncodingError) as exc:
                if attempt == 2:
                    raise
                # URLs/headers and exception text can contain private data.
                log.warning("Alpaca GET transport %s; retry %d/2",
                            type(exc).__name__, attempt + 1)
                time.sleep(0.5 * (attempt + 1))


def install_read_retries(client) -> None:
    """Install immediately after SDK construction, before its session is used."""
    previous = client._session
    if isinstance(previous, ReadRetrySession):
        return
    client._session = ReadRetrySession()
    previous.close()
