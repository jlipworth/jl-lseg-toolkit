"""Synchronous prediction-market transport and pagination primitives."""

import logging
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self

import httpx

logger = logging.getLogger(__name__)

# Seconds. Longer waits are cut short; the retries then run out and raise.
MAX_RETRY_AFTER = 60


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
            retry_after = 0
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
                seconds = response.headers.get("Retry-After", "")
                if seconds.isdecimal():
                    retry_after = min(int(seconds), MAX_RETRY_AFTER)
            delay = max(2**attempt, retry_after)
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


def cursor_pages(
    fetch: Callable[[str | None], tuple[list[dict], str | None]],
    *,
    max_pages: int | None = None,
    state: Pagination | None = None,
) -> Iterator[list[dict]]:
    """Yield pages until the cursor runs out, recording an early stop in state."""
    validate_limits(1, max_pages)
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        page, cursor = fetch(cursor)
        if page:
            yield page
        if not cursor:
            return
        if not page:
            raise RuntimeError("Empty page with a continuation cursor")
        if cursor in seen:
            raise RuntimeError(f"Pagination cursor cycle at {cursor!r}")
        seen.add(cursor)
        if max_pages is not None and len(seen) >= max_pages:
            (state or Pagination()).truncate(f"max_pages={max_pages}")
            return


def cursor_rows(
    fetch: Callable[[str | None], tuple[list[dict], str | None]],
    *,
    max_pages: int | None = None,
) -> list[dict]:
    return [row for page in cursor_pages(fetch, max_pages=max_pages) for row in page]
