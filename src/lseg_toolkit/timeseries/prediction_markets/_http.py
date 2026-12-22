"""Synchronous prediction-market transport and pagination primitives."""

import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self

import httpx

logger = logging.getLogger(__name__)


class HTTPTransport:
    """Use a pooled client in a context, or borrow an injected client.

    Standalone requests retain the module-level httpx.get dispatch. The owner
    of an injected client is responsible for closing it.

    Up to ``burst`` requests go out at once, then one per ``interval`` seconds.
    Threads can share one transport.
    """

    def __init__(
        self,
        *,
        http_client: httpx.Client | None = None,
        headers: dict[str, str] | None = None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        interval: float = 0.06,
        burst: int = 1,
        timeout: float = 30.0,
        retries: int = 3,
    ) -> None:
        self._client = http_client
        self._owned = http_client is None
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        self._interval = interval
        self._burst = burst
        self._retries = retries
        self._lock = threading.Lock()
        # When the allowance is full again.
        self._refilled_at = float("-inf")
        self._options: dict[str, Any] = {"timeout": timeout}
        if headers is not None:
            self._options["headers"] = headers

    def __enter__(self) -> Self:
        if self._client is None:
            self._client = httpx.Client()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if self._owned and self._client is not None:
            self._client.close()
            self._client = None

    def _throttle(self) -> None:
        with self._lock:
            now = self._clock()
            delay = self._refilled_at - (self._burst - 1) * self._interval - now
            self._refilled_at = max(self._refilled_at, now) + self._interval
        if delay > 0:
            self._sleep(delay)

    def _get_json(self, url: str, params: dict | None) -> Any:
        get = self._client.get if self._client is not None else httpx.get
        for attempt in range(self._retries + 1):
            self._throttle()
            try:
                response = get(url, params=params, **self._options)
            except (
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.RemoteProtocolError,
            ) as exc:
                if attempt == self._retries:
                    raise
                reason = type(exc).__name__
            else:
                status = response.status_code
                if attempt == self._retries or not (
                    status == 429 or 500 <= status < 600
                ):
                    response.raise_for_status()
                    return response.json()
                reason = str(status)
            delay = 2**attempt
            logger.warning("GET %s failed (%s), retrying in %ds", url, reason, delay)
            self._sleep(delay)
        raise ValueError("retries must be nonnegative")


def validate_limits(limit: int, max_pages: int | None = None) -> None:
    if limit <= 0 or (max_pages is not None and max_pages <= 0):
        raise ValueError("limit and max_pages must be positive")


@dataclass
class Pagination:
    """Track incomplete responses even when the public API returns a list."""

    reason: str | None = None

    @property
    def complete(self) -> bool:
        return self.reason is None

    def truncate(self, reason: str) -> None:
        self.reason = reason
        logger.warning("Pagination truncated: %s", reason)


def offset_pages(
    fetch: Callable[[int], list[dict]],
    limit: int,
    max_pages: int | None,
    state: Pagination,
) -> Iterator[list[dict]]:
    """Yield pages, detecting ignored offsets without retaining every row."""
    validate_limits(limit, max_pages)
    seen: set[int] = set()
    offset = 0
    while True:
        rows = fetch(offset)
        if not rows:
            return
        if len(rows) >= limit:
            fingerprint = hash(json.dumps(rows, sort_keys=True))
            if fingerprint in seen:
                state.truncate(f"repeated page at offset {offset}")
                return
            seen.add(fingerprint)
        yield rows
        if len(rows) < limit:
            return
        offset += limit
        if max_pages is not None and offset >= max_pages * limit:
            state.truncate(f"max_pages={max_pages}")
            return


def cursor_rows(
    fetch: Callable[[str | None], tuple[list[dict], str | None]],
    *,
    cursor: str | None = None,
    max_pages: int | None = None,
) -> list[dict]:
    validate_limits(1, max_pages)
    seen: set[str | None] = set()
    rows: list[dict] = []
    while True:
        if cursor in seen:
            raise RuntimeError(f"Pagination cursor cycle at {cursor!r}")
        seen.add(cursor)
        page, cursor = fetch(cursor)
        rows.extend(page)
        if not cursor:
            return rows
        if not page:
            raise RuntimeError("Empty page with a continuation cursor")
        if max_pages is not None and len(seen) >= max_pages:
            logger.warning("Pagination truncated: max_pages=%d", max_pages)
            return rows
