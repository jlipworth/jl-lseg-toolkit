"""
LSEG Data Client with batching, retry logic, and input validation.

Provides a guarded wrapper for LSEG Data Library API calls with:
- Batch requests (multiple RICs in single API call)
- Retry logic with exponential backoff
- Rate limiting between requests
- Input validation
- Consistent error handling
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import partial, wraps
from itertools import batched
from typing import TypeVar

import lseg.data as rd
import pandas as pd

from lseg_toolkit.client.session import SESSION_LOCK, SessionManager
from lseg_toolkit.exceptions import (
    DataRetrievalError,
    DataValidationError,
    ProviderUnavailableError,
    SessionError,
)
from lseg_toolkit.timeseries._bars import request_bars, supports
from lseg_toolkit.timeseries.constants import VALID_INTERVALS

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Days of bars that fit in one provider page at 24 hours a day (measured
# 2026-12-22). The SDK compares timedelta.seconds, not total_seconds(), when it
# decides whether to fetch another page, so a longer request can silently lose
# its oldest bars.
_PAGE_DAYS = {"1min": 30, "5min": 90, "10min": 90, "30min": 90, "hourly": 90}

# LSEG serves 5 requests a second and queues the rest, so more workers only wait.
_BAR_WORKERS = 8
# Requests sent before other threads may use the shared session.
_BAR_BATCH = 40


def _page_windows(start: str, end: str, interval: str) -> list[tuple[str, str]]:
    """Split an intraday request so that no window needs a second page."""
    days = _PAGE_DAYS.get(interval)
    if days is None:
        return [(start, end)]
    size, step = timedelta(days=days), timedelta(seconds=1)
    first, last = datetime.fromisoformat(start), datetime.fromisoformat(end)
    if first.tzinfo is None or last.tzinfo is None:
        # Compare mixed inputs as UTC, the timezone LSEG assumes.
        first = first.replace(tzinfo=first.tzinfo or UTC)
        last = last.replace(tzinfo=last.tzinfo or UTC)
    if last - first < size:
        return [(start, end)]
    windows = []
    while first <= last:
        stop = min(first + size - step, last)
        windows.append((first.isoformat(), stop.isoformat()))
        first = stop + step
    return windows


# LSEG's default session is process-global. Serialize calls and lifecycle changes;
# per-client locks alone cannot protect the shared SDK session.
_request_lock = SESSION_LOCK
_last_request_time = 0.0


def _serialized[**P, R](method: Callable[P, R]) -> Callable[P, R]:
    @wraps(method)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        with _request_lock:
            return method(*args, **kwargs)

    return wrapped


def _align_history_batch(
    frame: pd.DataFrame, batch: list[str], template: pd.DataFrame | None
) -> pd.DataFrame:
    """Preserve the first batch's instrument dimension across SDK layouts."""
    wide = isinstance(frame.columns, pd.MultiIndex)
    indexed = isinstance(frame.index, pd.MultiIndex)
    if wide:
        if indexed or frame.columns.nlevels != 2:
            raise DataRetrievalError("Invalid wide history layout")
        instruments = frame.columns.get_level_values(0)
    elif indexed:
        if frame.index.nlevels != 2 or "Instrument" in frame:
            raise DataRetrievalError("Ambiguous stacked history layout")
        instruments = frame.index.get_level_values(1)
    elif "Instrument" in frame:
        instruments = pd.Index(frame["Instrument"])
    elif len(batch) == 1:
        instruments = pd.Index(batch)
    else:
        raise DataRetrievalError("Multi-RIC history has no instrument identifiers")
    if not instruments.isin(batch).all():
        raise DataRetrievalError(f"Unexpected instrument in history for {batch}")

    if template is None:
        if wide or indexed or "Instrument" in frame:
            return frame
        return pd.concat({batch[0]: frame}, axis=1)

    want_wide = isinstance(template.columns, pd.MultiIndex)
    if wide and want_wide:
        return frame.set_axis(frame.columns.set_names(template.columns.names), axis=1)
    if wide != want_wide and len(batch) != 1:
        raise DataRetrievalError("Inconsistent history batch layouts")

    # Convert through a flat date index, retaining each row's instrument.
    if wide:
        frame = frame.droplevel(0, axis=1)
    if indexed:
        frame = frame.droplevel(1).assign(Instrument=instruments)
    if want_wide:
        result = pd.concat(
            {batch[0]: frame.drop(columns="Instrument", errors="ignore")}, axis=1
        )
        result.columns.names = template.columns.names
        return result
    if "Instrument" not in frame:
        frame = frame.assign(Instrument=batch[0])
    if isinstance(template.index, pd.MultiIndex):
        return frame.set_index("Instrument", append=True).rename_axis(
            template.index.names
        )
    return frame.rename_axis(template.index.names)


@dataclass
class ClientConfig:
    """Configuration for LSEGDataClient."""

    max_retries: int = 3
    retry_delay: float = 1.0
    rate_limit_delay: float = 0.05  # Reduced from 0.1 for faster batching
    max_rics_per_request: int = (
        100  # Increased from 50 - LSEG handles 100+ RICs per call
    )
    validate_inputs: bool = True


@dataclass
class LSEGDataClient:
    """
    Guarded wrapper for LSEG Data Library API calls.

    Provides:
    - Batch requests for multiple RICs (reduces API calls)
    - Retry logic with exponential backoff
    - Rate limiting between requests
    - Input validation
    - Consistent error handling

    Example:
        >>> client = LSEGDataClient()
        >>> df = client.get_history(
        ...     rics=["TYc1", "USc1", "TUc1"],
        ...     start="2024-01-01",
        ...     end="2024-12-31",
        ...     fields=["OPEN_PRC", "HIGH_1", "LOW_1", "TRDPRC_1", "SETTLE"],
        ... )
    """

    config: ClientConfig = field(default_factory=ClientConfig)
    _session: SessionManager | None = field(default=None, init=False, repr=False)

    @_serialized
    def _rate_limit(self) -> None:
        """Enforce rate limiting between requests."""
        global _last_request_time
        elapsed = time.monotonic() - _last_request_time
        if elapsed < self.config.rate_limit_delay:
            time.sleep(self.config.rate_limit_delay - elapsed)
        _last_request_time = time.monotonic()

    @_serialized
    def _request(self, fetch: Callable[[], T]) -> T:
        # Another owner may close the shared session during retry backoff.
        self._ensure_session()
        self._rate_limit()
        return fetch()

    def _retry_with_backoff(
        self,
        func: Callable[[], T],
        operation: str,
    ) -> T:
        """
        Execute function with retry logic and exponential backoff.

        Args:
            func: Function to execute.
            operation: Description for error messages.

        Returns:
            Result from function.

        Raises:
            DataRetrievalError: If the request itself is at fault.
            ProviderUnavailableError: If all retries fail.
        """
        last_exception: Exception | None = None

        for attempt in range(self.config.max_retries):
            try:
                return func()
            except Exception as e:
                last_exception = e
                error_str = str(e).lower()

                # Don't retry on permanent failures (including SDK TypeErrors
                # such as UniverseContainer indexing bugs on invalid RICs).
                permanent_errors = [
                    "invalid",
                    "not found",
                    "unknown",
                    "access denied",
                    "permission",
                ]
                if isinstance(e, TypeError) or any(
                    x in error_str for x in permanent_errors
                ):
                    if isinstance(e, SessionError):
                        raise
                    raise DataRetrievalError(
                        f"Permanent failure in {operation}: {e}"
                    ) from e

                # Retry on transient failures
                if attempt < self.config.max_retries - 1:
                    delay = self.config.retry_delay * (2**attempt)
                    logger.warning(
                        f"Attempt {attempt + 1}/{self.config.max_retries} failed "
                        f"for {operation}: {e}. Retrying in {delay:.1f}s..."
                    )
                    time.sleep(delay)
                else:
                    logger.error(f"All retries exhausted for {operation}")

        if isinstance(last_exception, SessionError):
            raise last_exception
        raise ProviderUnavailableError(
            f"Failed to {operation} after {self.config.max_retries} attempts: "
            f"{last_exception}"
        ) from last_exception

    def _validate_date_range(self, start: str, end: str) -> None:
        """
        Validate date range inputs.

        Raises:
            DataValidationError: If dates are invalid.
        """
        try:
            start_date = datetime.fromisoformat(start)
            end_date = datetime.fromisoformat(end)
        except ValueError as e:
            raise DataValidationError(
                f"Invalid date format. Use ISO format (YYYY-MM-DD): {e}"
            ) from e

        if (start_date.tzinfo is None) != (end_date.tzinfo is None):
            cmp_start = start_date.replace(tzinfo=None)
            cmp_end = end_date.replace(tzinfo=None)
        else:
            cmp_start, cmp_end = start_date, end_date

        if cmp_start > cmp_end:
            raise DataValidationError(
                f"Start date ({start}) cannot be after end date ({end})"
            )

        # Warn about future dates
        now = datetime.now(start_date.tzinfo)
        if start_date > now:
            logger.warning(
                f"Start date {start} is in the future. "
                f"LSEG may not return data for future dates."
            )

    def _validate_interval(self, interval: str) -> None:
        """
        Validate interval string.

        Raises:
            DataValidationError: If interval is invalid.
        """
        if interval not in VALID_INTERVALS:
            raise DataValidationError(
                f"Invalid interval '{interval}'. Valid options: {VALID_INTERVALS}"
            )

    @_serialized
    def _ensure_session(self) -> None:
        """
        Ensure LSEG session is open, opening it if necessary.

        Uses SessionManager for consistent session handling across the toolkit.
        Auto-opens on first use.
        """
        if self._session is None:
            self._session = SessionManager(auto_open=True)
        elif not self._session.is_open:
            self._session.open_session()

    @_serialized
    def reconnect(self) -> None:
        """Reopen the process-wide session after a failed health check."""
        if self._session is None:
            self._session = SessionManager(auto_open=False)
        self._session.reconnect()

    @_serialized
    def close(self) -> None:
        """Close this client's session; subsequent requests reopen it lazily."""
        if self._session is not None:
            self._session.close_session()
            self._session = None

    def __enter__(self) -> LSEGDataClient:
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def get_history(
        self,
        rics: str | list[str],
        start: str | date,
        end: str | date,
        fields: list[str] | None = None,
        interval: str = "daily",
        *,
        raise_on_none: bool = False,
    ) -> pd.DataFrame:
        """
        Fetch historical time series data with batching.

        This is the primary method for fetching time series data.
        Automatically batches large RIC lists into multiple requests.

        Args:
            rics: Single RIC or list of RICs.
            start: Start date (ISO format or date object).
            end: End date (ISO format or date object).
            fields: List of fields to retrieve.
            interval: Data interval (daily, hourly, etc).
            raise_on_none: Treat an absent SDK response as a retrieval failure.

        Returns:
            DataFrame with time series data. Multiple RICs may use wide
            (RIC, field) columns or stacked rows with instrument identity.

        Raises:
            DataRetrievalError: If fetch fails after retries.
            DataValidationError: If inputs are invalid.
            SessionError: If LSEG session is not open.
        """
        # Normalize inputs
        if isinstance(rics, str):
            rics = [rics]
        if isinstance(start, date):
            start = start.isoformat()
        if isinstance(end, date):
            end = end.isoformat()

        if not rics:
            return pd.DataFrame()

        # Validate inputs
        if self.config.validate_inputs:
            self._validate_date_range(start, end)
            self._validate_interval(interval)

        if supports(rics, fields, interval):
            return self._get_bars(rics, start, end, fields, interval)

        # Batch large RIC lists
        if len(rics) > self.config.max_rics_per_request:
            return self._batch_get_history(
                rics,
                start,
                end,
                fields,
                interval,
                raise_on_none=raise_on_none,
            )

        windows = _page_windows(start, end, interval)
        if len(windows) > 1:
            pages: list[pd.DataFrame] = []
            for window_start, window_end in windows:
                page = self.get_history(
                    rics,
                    window_start,
                    window_end,
                    fields,
                    interval,
                    raise_on_none=raise_on_none,
                )
                if page.empty:
                    continue
                if len(rics) > 1:
                    page = _align_history_batch(page, rics, pages[0] if pages else None)
                pages.append(page)
            return pd.concat(pages) if pages else pd.DataFrame()

        def _fetch() -> pd.DataFrame:
            df = rd.get_history(
                universe=rics,
                fields=fields,
                start=start,
                end=end,
                interval=interval,
            )

            if df is None:
                if raise_on_none:
                    raise DataRetrievalError(
                        f"rd.get_history returned None for {len(rics)} RICs ({rics[:3]})"
                    )
                logger.warning(
                    f"rd.get_history returned None for {len(rics)} RICs. "
                    f"This may indicate invalid RICs or no data available."
                )
                return pd.DataFrame()

            if df.empty:
                logger.info(
                    f"No data returned for {len(rics)} RICs from {start} to {end}. "
                    f"RICs may be valid but no data exists for this period."
                )

            return df

        ric_summary = rics[:3] if len(rics) > 3 else rics
        return self._retry_with_backoff(
            lambda: self._request(_fetch),
            f"get_history({ric_summary}..., {start} to {end}, {interval})",
        )

    def _get_bars(
        self,
        rics: list[str],
        start: str,
        end: str,
        fields: list[str] | None,
        interval: str,
    ) -> pd.DataFrame:
        """Fetch intraday bars, several pages at a time.

        A RIC that LSEG rejects is left out with a warning, unless none remain.
        """
        rics = list(dict.fromkeys(rics))
        requests = [
            (ric, first, last)
            for first, last in _page_windows(start, end, interval)
            for ric in rics
        ]
        pages: dict[tuple[str, str, str], pd.DataFrame] = {}
        rejected: dict[str, Exception] = {}

        def attempt(request: tuple[str, str, str]) -> pd.DataFrame | Exception:
            try:
                return request_bars(*request, interval, fields)
            except Exception as exc:
                return exc

        def fetch(batch: tuple[tuple[str, str, str], ...]) -> None:
            # A retry repeats only the pages that are still missing.
            pending = [r for r in batch if r not in pages and r[0] not in rejected]
            failure: Exception | None = None
            with ThreadPoolExecutor(_BAR_WORKERS) as pool:
                for request, result in zip(
                    pending, pool.map(attempt, pending), strict=True
                ):
                    if isinstance(result, pd.DataFrame):
                        pages[request] = result
                    elif type(result) is DataRetrievalError:
                        rejected[request[0]] = result
                    else:
                        failure = result
            if failure is not None:
                raise failure

        for batch in batched(requests, _BAR_BATCH):
            self._retry_with_backoff(
                partial(self._request, partial(fetch, batch)),
                f"get_history({rics[:3]}..., {start} to {end}, {interval})",
            )

        for exc in rejected.values():
            if len(rejected) == len(rics):
                raise DataRetrievalError(
                    f"Permanent failure in get_history: {exc}"
                ) from exc
            logger.warning("LSEG rejected %s", exc)

        histories = {}
        for ric in rics:
            found = [
                page
                for request, page in pages.items()
                if request[0] == ric and ric not in rejected and not page.empty
            ]
            if found:
                histories[ric] = pd.concat(found).convert_dtypes()
        if not histories:
            return pd.DataFrame()
        if len(rics) == 1:
            return histories[rics[0]].rename_axis(columns=rics[0])
        return pd.concat(histories, axis=1)

    def _batch_get_history(
        self,
        rics: list[str],
        start: str,
        end: str,
        fields: list[str] | None,
        interval: str,
        *,
        raise_on_none: bool = False,
    ) -> pd.DataFrame:
        """
        Fetch history in batches for large RIC lists.

        Args:
            rics: List of RICs (can be large).
            start: Start date string.
            end: End date string.
            fields: Fields to retrieve.
            interval: Data interval.
            raise_on_none: Raise DataRetrievalError if SDK returns None.

        Returns:
            Combined DataFrame from all batches.
        """
        batch_size = self.config.max_rics_per_request
        all_results: list[pd.DataFrame] = []

        for number, chunk in enumerate(batched(rics, batch_size), 1):
            batch = list(chunk)
            logger.info(
                f"Fetching batch {number}/{(len(rics) + batch_size - 1) // batch_size}: "
                f"{len(batch)} RICs"
            )

            df = self.get_history(
                rics=batch,
                start=start,
                end=end,
                fields=fields,
                interval=interval,
                raise_on_none=raise_on_none,
            )

            if df.empty:
                continue

            template = all_results[0] if all_results else None
            all_results.append(_align_history_batch(df, batch, template))

        if not all_results:
            return pd.DataFrame()

        wide = isinstance(all_results[0].columns, pd.MultiIndex)
        return pd.concat(all_results, axis=1 if wide else 0)

    def get_data(
        self,
        rics: str | list[str],
        fields: list[str],
    ) -> pd.DataFrame:
        """
        Fetch current snapshot data with batching.

        Args:
            rics: Single RIC or list of RICs.
            fields: List of fields to retrieve.

        Returns:
            DataFrame with snapshot data, one row per RIC.

        Raises:
            DataRetrievalError: If fetch fails after retries.
            DataValidationError: If inputs are invalid.
            SessionError: If LSEG session is not open.
        """
        # Normalize
        if isinstance(rics, str):
            rics = [rics]

        if not rics:
            raise DataValidationError("RICs list cannot be empty")
        if not fields:
            raise DataValidationError("Fields list cannot be empty")

        # Batch large RIC lists
        if len(rics) > self.config.max_rics_per_request:
            return self._batch_get_data(rics, fields)

        def _fetch() -> pd.DataFrame:
            df = rd.get_data(universe=rics, fields=fields)

            if df is None:
                logger.warning(
                    f"rd.get_data returned None for {len(rics)} RICs. "
                    f"This may indicate invalid RICs."
                )
                return pd.DataFrame()

            return df

        ric_summary = rics[:3] if len(rics) > 3 else rics
        return self._retry_with_backoff(
            lambda: self._request(_fetch),
            f"get_data({ric_summary}..., {fields[:3]}...)",
        )

    def _batch_get_data(
        self,
        rics: list[str],
        fields: list[str],
    ) -> pd.DataFrame:
        """
        Fetch snapshot data in batches for large RIC lists.

        Args:
            rics: List of RICs.
            fields: Fields to retrieve.

        Returns:
            Combined DataFrame from all batches.
        """
        batch_size = self.config.max_rics_per_request
        all_results: list[pd.DataFrame] = []

        for number, chunk in enumerate(batched(rics, batch_size), 1):
            batch = list(chunk)
            logger.info(
                f"Fetching snapshot batch {number}/{(len(rics) + batch_size - 1) // batch_size}"
            )

            df = self.get_data(rics=batch, fields=fields)
            if not df.empty:
                all_results.append(df)

        if not all_results:
            return pd.DataFrame()

        return pd.concat(all_results, ignore_index=True)


# Module-level singleton
_default_client: LSEGDataClient | None = None


@_serialized
def get_client(config: ClientConfig | None = None) -> LSEGDataClient:
    """
    Get the default LSEG data client (singleton).

    Args:
        config: Optional custom configuration. If provided on first call,
                this configuration is used for the singleton.

    Returns:
        The default LSEGDataClient instance.
    """
    global _default_client
    if _default_client is None:
        _default_client = LSEGDataClient(config or ClientConfig())
    return _default_client


@_serialized
def reset_client() -> None:
    """Reset the singleton client (useful for testing)."""
    global _default_client
    if _default_client is not None:
        _default_client.close()
    _default_client = None
