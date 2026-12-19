"""
Async Cache Layer for LSEG time series data.

Provides cache-first architecture with:
- Async/await concurrency for parallel multi-RIC fetching
- Granularity-aware gap detection (daily data doesn't satisfy 5min requests)
- Instrument validation against known set from constants.py

Example:
    >>> cache = DataCache()
    >>> df = cache.get_or_fetch(ric="TYc1", start="2024-01-01", end="2024-12-31")

    >>> # Async usage
    >>> results = await cache.async_get_or_fetch_many(
    ...     rics=["TYc1", "USc1", "FVc1"],
    ...     start="2024-01-01",
    ...     end="2024-12-31"
    ... )
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from itertools import batched
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pandas as pd

from lseg_toolkit.exceptions import DataRetrievalError, InstrumentNotFoundError
from lseg_toolkit.timeseries import storage
from lseg_toolkit.timeseries._registry import InstrumentRegistry as InstrumentRegistry
from lseg_toolkit.timeseries.calendars import sessions_in_range
from lseg_toolkit.timeseries.client import LSEGDataClient, get_client

# Preserve the original cache module's constants for callers importing them here.
from lseg_toolkit.timeseries.constants import (  # noqa: F401
    ASIAN_BOND_FUTURES_MAPPING,
    BENCHMARK_FIXINGS,
    COMMODITY_FUTURES_MAPPING,
    EQUITY_INDEX_RICS,
    EUR_FRA_TENORS,
    EUR_IRS_TENORS,
    EUR_OIS_TENORS,
    EURIBOR_RICS,
    EUROPEAN_FUTURES_MAPPING,
    FRA_CURRENCIES,
    FRA_TENORS,
    FX_FUTURES_MAPPING,
    FX_SPOT_RICS,
    G7_IRS_CURRENCIES,
    G7_IRS_TENORS,
    G7_OIS_CURRENCIES,
    G7_OIS_TENORS,
    GBP_FRA_TENORS,
    GBP_IRS_TENORS,
    GBP_OIS_TENORS,
    INDEX_FUTURES_MAPPING,
    SOFR_FIXING_RICS,
    SOVEREIGN_YIELD_RICS,
    STIR_CME_TO_LSEG,
    STIR_FUTURES_RICS,
    TREASURY_FUTURES_MAPPING,
    USD_DEPOSIT_TENORS,
    USD_FRA_TENORS,
    USD_IRS_TENORS,
    USD_OIS_TENORS,
    USD_REPO_RICS,
    VOLATILITY_INDEX_RICS,
    get_eur_ois_ric,
)
from lseg_toolkit.timeseries.enums import AssetClass, DataShape, Granularity
from lseg_toolkit.timeseries.fed_funds import (
    fetch_fed_funds_daily,
    fetch_fed_funds_hourly,
    fetch_fed_funds_strip,
    parse_ff_continuous_rank,
)
from lseg_toolkit.timeseries.fetch import (
    _call_get_history,
    _clamp_frame,
    _lseg_history_bounds,
    _split_multi_ric_response,
)
from lseg_toolkit.timeseries.storage import (
    FieldMapper,
    get_data_shape,
    get_instrument,
    get_instrument_id,
    load_timeseries,
    load_timestamps,
    save_timeseries,
)
from lseg_toolkit.timeseries.storage import (
    save_instrument as save_instrument,
)
from lseg_toolkit.timeseries.storage.fetch_coverage import (
    load_fetch_coverage,
    save_fetch_coverage,
)
from lseg_toolkit.timeseries.storage.types import SHAPES

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    import psycopg

logger = logging.getLogger(__name__)


class CacheError(Exception):
    """Base exception for cache operations."""


class FetchStatus(StrEnum):
    """Status of a fetch operation."""

    SUCCESS = "success"
    FROM_CACHE = "from_cache"
    PARTIAL = "partial"  # Some data from cache, some fetched
    FAILED = "failed"
    NOT_FOUND = "not_found"


@dataclass
class FetchResult:
    """Result of a single RIC fetch operation."""

    ric: str
    status: FetchStatus
    data: pd.DataFrame | None = None
    error: str | None = None
    rows_fetched: int = 0
    rows_from_cache: int = 0
    complete: bool = True
    coverage_verified: bool = False

    @property
    def total_rows(self) -> int:
        """Number of distinct observations returned to the caller."""
        return len(self.data) if self.data is not None else 0

    def unwrap(self) -> pd.DataFrame:
        """Raise the appropriate public exception for failed single requests."""
        if self.status == FetchStatus.NOT_FOUND:
            raise InstrumentNotFoundError(
                self.error or f"Unknown instrument: {self.ric}"
            )
        if not self.success:
            raise DataRetrievalError(self.error or f"Failed to fetch {self.ric}")
        return self.data if self.data is not None else pd.DataFrame()

    def batch_frame(self) -> pd.DataFrame:
        """Keep a failed symbol in a batch without discarding other results."""
        try:
            return self.unwrap()
        except (InstrumentNotFoundError, DataRetrievalError) as exc:
            logger.warning("Failed to fetch %s: %s", self.ric, exc)
            return pd.DataFrame()

    @property
    def success(self) -> bool:
        """Whether the operation succeeded."""
        return (
            self.complete
            and self.error is None
            and self.status
            in (
                FetchStatus.SUCCESS,
                FetchStatus.FROM_CACHE,
                FetchStatus.PARTIAL,
            )
        )


@dataclass
class CacheConfig:
    """Configuration for DataCache."""

    max_concurrent_fetches: int = 5
    executor_workers: int = 4
    validate_instruments: bool = True
    auto_register_instruments: bool = True
    # Explicit market calendars avoid interpreting holidays as missing data.
    exchange_calendars: dict[str, str] = field(default_factory=dict)
    # Optional exact expected bar timestamps, e.g. for an instrument-specific session.
    expected_timestamps: (
        Callable[[str, date, date, Granularity], pd.DatetimeIndex] | None
    ) = None


# Module-level singleton registry
_registry: InstrumentRegistry | None = None


def get_registry() -> InstrumentRegistry:
    """Get the instrument registry singleton."""
    global _registry
    if _registry is None:
        _registry = InstrumentRegistry()
    return _registry


def _single_frame(raw: pd.DataFrame, ric: str, start: date, end: date) -> pd.DataFrame:
    if isinstance(raw.index, pd.MultiIndex) or "Instrument" in raw:
        frames = _split_multi_ric_response(raw, {ric: ric})
        if not raw.empty and ric not in frames:
            raise DataRetrievalError(f"No usable history for {ric}")
        raw = frames.get(ric, pd.DataFrame())
    return _clamp_frame(FieldMapper.single_instrument(raw, ric), start, end)


def fetch_single_history(
    client: LSEGDataClient, ric: str, start: date, end: date, granularity: Granularity
) -> pd.DataFrame:
    """Fetch one cache or scheduler chunk with strict provider response handling."""
    req_start, req_end = _lseg_history_bounds(start, end, granularity)
    rank = parse_ff_continuous_rank(ric)
    if rank is None:
        raw = _call_get_history(
            client,
            rics=ric,
            start=req_start,
            end=req_end,
            fields=None,
            interval=granularity.value,
            raise_on_none=True,
        )
        return _single_frame(raw, ric, start, end)

    fetch = {
        Granularity.DAILY: fetch_fed_funds_daily,
        Granularity.HOURLY: fetch_fed_funds_hourly,
    }.get(granularity)
    if fetch is None:
        raise DataRetrievalError(f"{ric} supports only daily/hourly extraction")
    had_rows = False

    def get_history(**kwargs: Any) -> pd.DataFrame:
        nonlocal had_rows
        kwargs["raise_on_none"] = True
        raw = _call_get_history(client, **kwargs)
        frame = _single_frame(raw, kwargs["rics"], start, end)
        had_rows = not frame.empty
        return frame

    view: Any = SimpleNamespace(get_history=get_history)
    result = fetch(view, start, end, rank=rank)
    if had_rows and result.empty:
        raise DataRetrievalError(f"No usable Fed Funds prices for {ric}")
    return _clamp_frame(result, start, end)


def _fetch_ff_batch(
    client: LSEGDataClient,
    ranks: list[int],
    start: date,
    end: date,
    interval: str,
    fetch_strip: Callable[..., dict[str, pd.DataFrame]],
) -> dict[str, pd.DataFrame | Exception]:
    """Keep successful strip members when the strip's own single-RIC retry fails."""
    errors: dict[str, Exception] = {}

    def get_history(**kwargs: Any) -> pd.DataFrame:
        kwargs["raise_on_none"] = True
        try:
            return _call_get_history(client, **kwargs)
        except Exception as exc:
            ric = kwargs["rics"]
            if not isinstance(ric, str):
                raise
            # Let the strip finish normalizing the other ranks, then restore this error.
            errors[ric] = exc
            return pd.DataFrame()

    view = SimpleNamespace(get_history=get_history)
    frames = fetch_strip(view, start, end, ranks=ranks, interval=interval)
    return {**frames, **errors}


def fetch_batch_history(
    client: LSEGDataClient,
    rics: list[str],
    start: date,
    end: date,
    granularity: Granularity,
    *,
    max_batch_size: int | None = None,
) -> dict[str, pd.DataFrame | Exception]:
    """Fetch compatible histories, isolating SDK failures to individual RICs."""
    if max_batch_size is None:
        limit = getattr(getattr(client, "config", None), "max_rics_per_request", None)
        max_batch_size = limit if isinstance(limit, int) else 100
    req_start, req_end = _lseg_history_bounds(start, end, granularity)
    regular: list[str] = []
    funds: dict[str, int] = {}
    for ric in dict.fromkeys(rics):
        rank = parse_ff_continuous_rank(ric)
        if rank is None:
            regular.append(ric)
        else:
            funds[ric] = rank

    results: dict[str, pd.DataFrame | Exception] = {}
    for group in (regular, list(funds)):
        for chunk in batched(group, max_batch_size):
            if len(chunk) == 1:
                continue
            try:
                if chunk[0] in funds:
                    strip = _fetch_ff_batch(
                        client,
                        [funds[ric] for ric in chunk],
                        start,
                        end,
                        granularity.value,
                        fetch_fed_funds_strip,
                    )
                    frames = {ric: strip.get(f"FFc{funds[ric]}") for ric in chunk}
                else:
                    raw = _call_get_history(
                        client,
                        rics=list(chunk),
                        start=req_start,
                        end=req_end,
                        fields=None,
                        interval=granularity.value,
                        raise_on_none=True,
                    )
                    frames = dict(
                        _split_multi_ric_response(raw, {ric: ric for ric in chunk})
                    )
                for ric, frame in frames.items():
                    if isinstance(frame, Exception):
                        results[ric] = frame
                    elif frame is not None:
                        frame = _single_frame(frame, ric, start, end)
                        if not frame.empty:
                            results[ric] = frame
            except Exception as exc:
                # A single invalid RIC can crash the SDK's whole frame builder.
                logger.warning("Retrying unresolved histories individually: %s", exc)

    for ric in rics:
        if ric not in results:
            try:
                results[ric] = fetch_single_history(
                    client, ric, start, end, granularity
                )
            except Exception as exc:
                results[ric] = exc
    return {ric: results[ric] for ric in rics}


@dataclass
class DateGap:
    """Represents a gap in stored data."""

    start: date
    end: date

    @property
    def days(self) -> int:
        """Number of days in the gap."""
        return (self.end - self.start).days + 1


def _schedule(
    symbol: str, start: date, end: date, granularity: Granularity, exchange: str | None
) -> pd.DatetimeIndex | None:
    if granularity != Granularity.DAILY:
        return None
    if exchange is None and (
        symbol in TREASURY_FUTURES_MAPPING
        or re.sub(r"c\d+$", "", symbol) in TREASURY_FUTURES_MAPPING.values()
    ):
        exchange = "CME"
    return sessions_in_range(exchange, start, end) if exchange else None


def _scheduled_gaps(
    expected_timestamps: pd.DatetimeIndex,
    actual_index: pd.Index,
    start_date: date,
    end_date: date,
    granularity: Granularity,
    today: date,
    refresh_mutable: bool,
) -> list[DateGap]:
    expected = pd.DatetimeIndex(pd.to_datetime(expected_timestamps, utc=True))
    expected = expected[(expected.date >= start_date) & (expected.date <= end_date)]
    if not refresh_mutable:
        # Post-fetch completeness only judges closed dates. An open session
        # or future trading day cannot yet have a complete set of bars.
        expected = expected[expected.date < today]
    actual = pd.DatetimeIndex(pd.to_datetime(actual_index, utc=True))
    if granularity == Granularity.DAILY:
        expected, actual = expected.normalize(), actual.normalize()
    missing = set(expected.difference(actual).date)
    if refresh_mutable and end_date >= today:
        missing.update(pd.date_range(max(start_date, today), end_date).date)
    missing_days = sorted(missing)
    gaps: list[DateGap] = []
    for day in missing_days:
        if gaps and day == gaps[-1].end + timedelta(days=1):
            gaps[-1].end = day
        else:
            gaps.append(DateGap(start=day, end=day))
    return gaps


def detect_gaps(
    conn: psycopg.Connection[dict[str, Any]],
    symbol: str,
    start_date: date,
    end_date: date,
    granularity: Granularity,
    *,
    cached_data: pd.DataFrame | None = None,
    expected_timestamps: pd.DatetimeIndex | None = None,
    exchange_calendar: str | None = None,
    covered_ranges: list[tuple[date, date]] | None = None,
    refresh_mutable: bool = True,
) -> list[DateGap]:
    """Find missing coverage, never infer trading sessions from weekdays alone.

    Daily Treasury futures use the CME calendar. Other markets can supply an
    exchange calendar, or exact expected timestamps for intraday bars. Without
    a known schedule, use successful request intervals (including empty results),
    never min/max rows. Absent coverage metadata, refetch the request.
    All returned gaps are clamped to the requested range.
    """
    if start_date > end_date:
        raise ValueError("start_date must be <= end_date")
    today = datetime.now(UTC).date()
    if not refresh_mutable:
        end_date = min(end_date, today - timedelta(days=1))
        if start_date > end_date:
            return []
    if expected_timestamps is None:
        expected_timestamps = _schedule(
            symbol, start_date, end_date, granularity, exchange_calendar
        )
    if expected_timestamps is not None:
        actual_index = (
            cached_data.index
            if cached_data is not None
            else load_timestamps(conn, symbol, start_date, end_date, granularity)
        )
        return _scheduled_gaps(
            expected_timestamps,
            actual_index,
            start_date,
            end_date,
            granularity,
            today,
            refresh_mutable,
        )

    # Subtract the UNION of covered intervals, retaining all disjoint holes.
    # A cursor also merges overlapping/adjacent ranges without database rewrites.
    if covered_ranges is None:
        instrument_id = get_instrument_id(conn, symbol)
        covered_ranges = (
            load_fetch_coverage(conn, instrument_id, granularity, start_date, end_date)
            if instrument_id is not None
            else []
        )
    return _uncovered_ranges(start_date, end_date, covered_ranges, today)


def _uncovered_ranges(
    start_date: date,
    end_date: date,
    covered_ranges: list[tuple[date, date]],
    today: date,
) -> list[DateGap]:
    cursor = start_date
    gaps = []
    for covered_start, covered_end in sorted(covered_ranges):
        covered_end = min(covered_end, today - timedelta(days=1))
        if covered_end < cursor or covered_start > end_date:
            continue
        if covered_start > cursor:
            gaps.append(DateGap(cursor, covered_start - timedelta(days=1)))
        if covered_end >= end_date:
            return gaps
        cursor = max(cursor, covered_end + timedelta(days=1))
    if cursor <= end_date:
        gaps.append(DateGap(cursor, end_date))
    return gaps


@dataclass
class _CacheState:
    ric: str
    start: date
    end: date
    granularity: Granularity
    instrument_id: int | None
    shape: DataShape
    provider: str
    cached: pd.DataFrame
    expected: pd.DatetimeIndex | None
    gaps: list[DateGap]
    fetched: list[tuple[DateGap, pd.DataFrame]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class DataCache:
    """Fetch missing observations on demand with sync and async batch support."""

    def __init__(
        self,
        config: CacheConfig | None = None,
        client: LSEGDataClient | None = None,
    ) -> None:
        """
        Initialize DataCache.

        Args:
            config: Cache configuration (uses defaults if None).
            client: LSEG data client (creates default if None).
        """
        self.config = config or CacheConfig()
        self.client = client or get_client()
        self.registry = get_registry()
        self._executor: ThreadPoolExecutor | None = None
        self._semaphore: asyncio.Semaphore | None = None
        # Per-RIC locks to prevent duplicate fetches for same RIC+granularity
        self._fetch_locks: dict[tuple[str, Granularity], asyncio.Lock] = {}

        # Check connectivity only; schema provisioning is an explicit operator step.
        with storage.get_connection():
            pass

    @property
    def executor(self) -> ThreadPoolExecutor:
        """Lazy initialization of thread pool executor."""
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self.config.executor_workers,
                thread_name_prefix="cache_fetch",
            )
        return self._executor

    @property
    def semaphore(self) -> asyncio.Semaphore:
        """Lazy initialization of concurrency semaphore."""
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.config.max_concurrent_fetches)
        return self._semaphore

    def _get_fetch_lock(self, ric: str, granularity: Granularity) -> asyncio.Lock:
        """Get or create a lock for a specific RIC+granularity combination.

        This prevents duplicate concurrent fetches for the same data.
        """
        key = (ric, granularity)
        if key not in self._fetch_locks:
            self._fetch_locks[key] = asyncio.Lock()
        return self._fetch_locks[key]

    def close(self) -> None:
        """Clean up resources."""
        if self._executor is not None:
            self._executor.shutdown(wait=False)
            self._executor = None

    def __enter__(self) -> DataCache:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    # -------------------------------------------------------------------------
    # Sync API
    # -------------------------------------------------------------------------

    def get_or_fetch(
        self,
        ric: str,
        start: str | date,
        end: str | date,
        granularity: Granularity = Granularity.DAILY,
    ) -> pd.DataFrame:
        """
        Get data from cache or fetch from LSEG if missing.

        Args:
            ric: Instrument RIC.
            start: Start date.
            end: End date.
            granularity: Data granularity.

        Returns:
            DataFrame with time series data.

        Raises:
            InstrumentNotFoundError: If RIC is not in known set.
            DataRetrievalError: If fetch fails.
        """
        result = self._get_or_fetch_single(ric, start, end, granularity)
        return result.unwrap()

    def get_or_fetch_many(
        self,
        rics: list[str],
        start: str | date,
        end: str | date,
        granularity: Granularity = Granularity.DAILY,
    ) -> dict[str, pd.DataFrame]:
        """
        Get data for multiple RICs from cache or fetch if missing.

        Args:
            rics: List of instrument RICs.
            start: Start date.
            end: End date.
            granularity: Data granularity.

        Returns:
            Dict mapping RIC to DataFrame.
        """
        return {
            ric: result.batch_frame()
            for ric, result in self._get_or_fetch_results(
                rics, start, end, granularity
            ).items()
        }

    def _get_or_fetch_single(
        self,
        ric: str,
        start: str | date,
        end: str | date,
        granularity: Granularity,
    ) -> FetchResult:
        """Internal implementation of get_or_fetch."""
        return self._get_or_fetch_results([ric], start, end, granularity)[ric]

    def _get_or_fetch_results(
        self,
        rics: list[str],
        start: str | date,
        end: str | date,
        granularity: Granularity,
    ) -> dict[str, FetchResult]:
        """Read all cache states, fetch matching gaps together, then write per RIC."""
        start_date = date.fromisoformat(start) if isinstance(start, str) else start
        end_date = date.fromisoformat(end) if isinstance(end, str) else end
        results: dict[str, FetchResult] = {}
        states: list[_CacheState] = []
        groups: dict[tuple[date, date, bool], list[tuple[_CacheState, DateGap]]] = {}
        for ric in dict.fromkeys(rics):
            if self.config.validate_instruments:
                try:
                    self.registry.validate(ric)
                except InstrumentNotFoundError as exc:
                    results[ric] = FetchResult(
                        ric, FetchStatus.NOT_FOUND, error=str(exc)
                    )
                    continue
            state = self._read_cache_state(ric, start_date, end_date, granularity)
            states.append(state)
            is_ff = parse_ff_continuous_rank(state.provider) is not None
            for gap in state.gaps:
                groups.setdefault((gap.start, gap.end, is_ff), []).append((state, gap))

        for (first, last, _), tasks in groups.items():
            providers = list(dict.fromkeys(state.provider for state, _ in tasks))
            batch = {}
            if len(providers) > 1 and "_fetch_from_lseg" not in vars(self):
                batch = fetch_batch_history(
                    self.client, providers, first, last, granularity
                )
            for state, gap in tasks:
                try:
                    raw = (
                        batch[state.provider]
                        if batch
                        else self._fetch_from_lseg(
                            state.provider, first, last, granularity
                        )
                    )
                    if isinstance(raw, Exception):
                        raise raw
                    frame = FieldMapper.provider_frame(raw, state.shape, state.provider)
                    state.fetched.append((gap, _clamp_frame(frame, first, last)))
                except Exception as exc:
                    logger.warning(
                        "Failed to fetch %s for gap %s: %s", state.ric, gap, exc
                    )
                    state.errors.append(f"{first}..{last}: {exc}")

        for state in states:
            results[state.ric] = self._finish_fetch(state)
        return {ric: results[ric] for ric in rics}

    def _finish_fetch(self, state: _CacheState) -> FetchResult:
        ric = state.ric
        if not state.gaps:
            return FetchResult(
                ric,
                FetchStatus.FROM_CACHE,
                state.cached,
                rows_from_cache=len(state.cached),
                coverage_verified=state.expected is not None,
            )

        fetched, errors = state.fetched, state.errors
        result = self._merge_and_finalize(state, fetched, errors)
        if state.instrument_id is not None and fetched:
            try:
                self._persist_fetched_gaps(state, fetched, result.success)
            except DataRetrievalError as exc:
                # The entire write transaction rolled back.
                errors.append(str(exc))
                return FetchResult(
                    ric,
                    FetchStatus.FAILED,
                    state.cached,
                    error="; ".join(errors),
                    rows_from_cache=len(state.cached),
                    complete=False,
                )
        return result

    def _read_cache_state(
        self, ric: str, start: date, end: date, granularity: Granularity
    ) -> _CacheState:
        if start > end:
            raise ValueError("start_date must be <= end_date")
        expected = None
        if self.config.expected_timestamps:
            expected = self.config.expected_timestamps(ric, start, end, granularity)
        if expected is None:
            expected = _schedule(
                ric, start, end, granularity, self.config.exchange_calendars.get(ric)
            )

        with storage.get_connection() as conn:
            instrument = get_instrument(conn, ric)
            if instrument is None:
                provider = self.registry.provider_ric(ric)
                shape = get_data_shape(
                    self.registry.get_asset_class(ric) or AssetClass.EQUITY
                )
                SHAPES[shape].validate(granularity)
                instrument_id = None
                if self.config.auto_register_instruments:
                    instrument_id = self.registry.register_instrument(
                        conn, ric, provider, validate=False
                    )
            else:
                instrument_id = instrument["id"]
                shape = DataShape(instrument["data_shape"])
                provider = instrument["lseg_ric"]
            coverage = (
                load_fetch_coverage(conn, instrument_id, granularity, start, end)
                if instrument_id is not None and expected is None
                else []
            )
            cached = (
                load_timeseries(
                    conn,
                    ric,
                    start,
                    end,
                    granularity,
                    data_shape=shape,
                    instrument_id=instrument_id,
                )
                if instrument_id is not None
                else pd.DataFrame()
            )

        cached = _clamp_frame(cached, start, end)
        today = datetime.now(UTC).date()
        gaps = (
            _uncovered_ranges(start, end, coverage, today)
            if expected is None
            else _scheduled_gaps(
                expected, cached.index, start, end, granularity, today, True
            )
        )
        return _CacheState(
            ric,
            start,
            end,
            granularity,
            instrument_id,
            shape,
            provider,
            cached,
            expected,
            gaps,
        )

    def _persist_fetched_gaps(
        self,
        state: _CacheState,
        fetched: list[tuple[DateGap, pd.DataFrame]],
        complete: bool,
    ) -> None:
        """Commit observations and successful request intervals together."""
        with storage.get_connection() as conn:
            # Lock the instrument row across the write transaction so a
            # concurrent reassignment cannot redirect these observations.
            try:
                has_lock = "for_share" in inspect.signature(get_instrument).parameters
            except (TypeError, ValueError):
                has_lock = False
            current = (
                get_instrument(conn, state.ric, for_share=True)
                if has_lock
                else get_instrument(conn, state.ric)
            )
            if current is None and self.config.auto_register_instruments:
                instrument_id = self.registry.register_instrument(
                    conn, state.ric, state.provider, validate=False
                )
                identity = (instrument_id, state.provider, state.shape.value)
            elif current is not None:
                instrument_id = current["id"]
                identity = (instrument_id, current["lseg_ric"], current["data_shape"])
            else:
                raise DataRetrievalError(
                    f"Instrument disappeared during fetch: {state.ric}"
                )
            if identity != (state.instrument_id, state.provider, state.shape.value):
                raise DataRetrievalError(
                    f"Instrument changed during fetch: {state.ric}"
                )

            for gap, frame in fetched:
                if not frame.empty:
                    rows = save_timeseries(
                        conn,
                        instrument_id,
                        frame,
                        state.granularity,
                        data_shape=state.shape,
                    )
                    if rows == 0:
                        raise DataRetrievalError(
                            f"No observations saved for {state.ric}"
                        )
                # A successful empty response is evidence for unknown schedules.
                if complete or state.expected is None:
                    save_fetch_coverage(
                        conn, instrument_id, state.granularity, gap.start, gap.end
                    )

    @staticmethod
    def _merge_and_finalize(
        state: _CacheState,
        fetched: list[tuple[DateGap, pd.DataFrame]],
        errors: list[str],
    ) -> FetchResult:
        frames = [frame for _, frame in fetched if not frame.empty]
        rows_fetched = sum(map(len, frames))
        if not state.cached.empty:
            frames.insert(0, state.cached)
        combined = pd.DataFrame()
        if frames:
            combined = pd.concat(frames) if len(frames) > 1 else frames[0]
            if not combined.index.is_unique:
                combined = combined[~combined.index.duplicated(keep="last")]
            if not combined.index.is_monotonic_increasing:
                combined = combined.sort_index()

        if (
            not errors
            and state.expected is not None
            and _scheduled_gaps(
                state.expected,
                combined.index,
                state.start,
                state.end,
                state.granularity,
                datetime.now(UTC).date(),
                False,
            )
        ):
            errors.append("Requested coverage remains incomplete after fetch")

        if errors:
            status = FetchStatus.FAILED
        elif state.cached.empty:
            status = FetchStatus.SUCCESS
        else:
            status = FetchStatus.PARTIAL if rows_fetched else FetchStatus.FROM_CACHE
        return FetchResult(
            state.ric,
            status,
            combined,
            rows_fetched=rows_fetched,
            rows_from_cache=len(state.cached),
            coverage_verified=state.expected is not None and not errors,
            complete=not errors,
            error="; ".join(errors) or None,
        )

    def _fetch_from_lseg(
        self,
        ric: str,
        start_date: date,
        end_date: date,
        granularity: Granularity,
    ) -> pd.DataFrame:
        """Fetch data from LSEG API."""
        interval = granularity.value

        logger.info(f"Fetching {ric} from {start_date} to {end_date} ({interval})")

        return fetch_single_history(self.client, ric, start_date, end_date, granularity)

    # -------------------------------------------------------------------------
    # Async API
    # -------------------------------------------------------------------------

    async def async_get_or_fetch(
        self,
        ric: str,
        start: str | date,
        end: str | date,
        granularity: Granularity = Granularity.DAILY,
    ) -> pd.DataFrame:
        """
        Async version of get_or_fetch.

        Wraps the sync LSEG client with run_in_executor for async compatibility.

        Args:
            ric: Instrument RIC.
            start: Start date.
            end: End date.
            granularity: Data granularity.

        Returns:
            DataFrame with time series data.

        Raises:
            InstrumentNotFoundError: If RIC is not in known set.
            DataRetrievalError: If fetch fails.
        """
        result = await self._async_get_or_fetch_single(ric, start, end, granularity)
        return result.unwrap()

    async def async_get_or_fetch_many(
        self,
        rics: list[str],
        start: str | date,
        end: str | date,
        granularity: Granularity = Granularity.DAILY,
        progress_callback: Callable[[str, int, int], None] | None = None,
    ) -> dict[str, pd.DataFrame]:
        """
        Fetch matching gaps together on a worker thread.

        Args:
            rics: List of instrument RICs.
            start: Start date.
            end: End date.
            granularity: Data granularity.
            progress_callback: Optional callback(ric, completed, total).

        Returns:
            Dict mapping RIC to DataFrame.
        """
        # Take overlapping locks in a stable order, including across single requests.
        async with self.semaphore, AsyncExitStack() as locks:
            for ric in sorted(set(rics)):
                await locks.enter_async_context(self._get_fetch_lock(ric, granularity))
            results = await asyncio.get_running_loop().run_in_executor(
                self.executor, self.get_or_fetch_many, rics, start, end, granularity
            )
        if progress_callback:
            for completed, ric in enumerate(rics, 1):
                progress_callback(ric, completed, len(rics))
        return results

    async def async_iter_fetch(
        self,
        rics: list[str],
        start: str | date,
        end: str | date,
        granularity: Granularity = Granularity.DAILY,
    ) -> AsyncIterator[FetchResult]:
        """
        Async iterator that yields results as they complete.

        Args:
            rics: List of instrument RICs.
            start: Start date.
            end: End date.
            granularity: Data granularity.

        Yields:
            FetchResult for each RIC as it completes.
        """

        async def fetch_one(ric: str) -> FetchResult:
            async with self.semaphore:
                return await self._async_get_or_fetch_single(
                    ric, start, end, granularity
                )

        tasks = [fetch_one(ric) for ric in rics]
        for coro in asyncio.as_completed(tasks):
            result = await coro
            yield result

    async def _async_get_or_fetch_single(
        self,
        ric: str,
        start: str | date,
        end: str | date,
        granularity: Granularity,
    ) -> FetchResult:
        """Async wrapper around sync _get_or_fetch_single using executor.

        Uses per-RIC locking to prevent duplicate concurrent fetches for the
        same RIC+granularity combination. If multiple coroutines request the
        same data, the first one fetches while others wait and then get cached data.
        """
        # Acquire per-RIC lock to prevent duplicate fetches
        lock = self._get_fetch_lock(ric, granularity)
        async with lock:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                self.executor,
                self._get_or_fetch_single,
                ric,
                start,
                end,
                granularity,
            )
