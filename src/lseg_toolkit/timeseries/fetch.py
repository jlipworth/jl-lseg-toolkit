"""
LSEG data fetch layer for time series extraction.

Provides functions to fetch time series data from LSEG Data Library.
Uses LSEGDataClient for batched requests, retry logic, and input validation.
"""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Callable, Iterable, Iterator
from datetime import date, timedelta
from functools import partial
from itertools import batched
from types import SimpleNamespace
from typing import Any

import pandas as pd

from lseg_toolkit.exceptions import (
    DataRetrievalError,
    InstrumentNotFoundError,
    ProviderUnavailableError,
    SessionError,
)
from lseg_toolkit.timeseries import fed_funds
from lseg_toolkit.timeseries._contracts import (
    CONTINUOUS_RIC_PATTERN,
    DELIVERY_PATTERN,
    delivery_ric,
)
from lseg_toolkit.timeseries.client import LSEGDataClient, get_client
from lseg_toolkit.timeseries.constants import (
    ALL_FUTURES_MAPPING,
    ASIAN_BOND_FUTURES_MAPPING,
    BOND_COLUMN_MAPPING,
    COLUMN_MAPPING,
    EUROPEAN_FUTURES_MAPPING,
    FX_SPOT_RICS,
    QUOTE_COLUMN_MAPPING,
    RATE_COLUMN_MAPPING,
    STIR_FUTURES_RICS,
    TREASURY_FUTURES_MAPPING,
    get_fra_ric,
    get_govt_yield_ric,
    get_ois_ric,
    get_treasury_yield_ric,
)
from lseg_toolkit.timeseries.enums import AssetClass, DataShape, Granularity
from lseg_toolkit.timeseries.storage import FieldMapper
from lseg_toolkit.timeseries.storage.types import SHAPES

logger = logging.getLogger(__name__)
GOVT_YIELD_SYMBOL_PATTERN = re.compile(
    r"^(?:(?P<country>[A-Z]{2}))?(?P<tenor>\d{1,2}[MY])T?$"
)


# =============================================================================
# Interval Mapping
# =============================================================================

GRANULARITY_TO_INTERVAL = {interval: interval.value for interval in Granularity}


# =============================================================================
# Symbol Resolution
# =============================================================================


def resolve_ric(symbol: str, asset_class: AssetClass | None = None) -> str:
    """
    Resolve a user symbol to LSEG RIC.

    Args:
        symbol: User-facing symbol (e.g., 'ZN', 'EURUSD', 'USD1MOIS')
        asset_class: Asset class hint for disambiguation.

    Returns:
        LSEG RIC code.

    Raises:
        InstrumentNotFoundError: If symbol cannot be resolved.

    Examples:
        >>> resolve_ric('ZN')  # -> 'TYc1'
        >>> resolve_ric('EURUSD')  # -> 'EUR='
        >>> resolve_ric('USD1MOIS')  # -> 'USD1MOIS='
    """
    symbol_upper = symbol.upper()
    rank = fed_funds.parse_ff_continuous_rank(symbol_upper)
    if rank is not None:
        return f"FFc{rank}"
    if symbol_upper.startswith("FF_CONTINUOUS") or re.fullmatch(
        r"FFC\d+", symbol_upper
    ):
        raise InstrumentNotFoundError(f"Invalid Fed Funds rank: {symbol}")

    # Check if it's already a RIC
    if "=" in symbol or CONTINUOUS_RIC_PATTERN.fullmatch(symbol):
        return symbol

    # Try futures mapping first (e.g., ZN -> TYc1)
    if symbol_upper in ALL_FUTURES_MAPPING:
        lseg_root = ALL_FUTURES_MAPPING[symbol_upper]
        return f"{lseg_root}c1"  # Default to front month continuous

    # Try FX spot (e.g., EURUSD -> EUR=)
    if symbol_upper in FX_SPOT_RICS:
        return FX_SPOT_RICS[symbol_upper]

    # Try STIR futures symbolic mapping (e.g., SOFR_3M -> SRAc1)
    if symbol_upper in STIR_FUTURES_RICS:
        return STIR_FUTURES_RICS[symbol_upper]

    # Auto-detect asset class patterns
    if asset_class == AssetClass.OIS or "OIS" in symbol_upper:
        return f"{symbol_upper}="

    if asset_class == AssetClass.GOVT_YIELD or (
        symbol_upper.endswith("T") and GOVT_YIELD_SYMBOL_PATTERN.fullmatch(symbol_upper)
    ):
        return parse_govt_yield_symbol(symbol_upper)[3]

    if asset_class == AssetClass.FRA or "X" in symbol_upper and "F" in symbol_upper:
        return f"{symbol_upper}="

    # Pass through if we can't identify it
    logger.warning(f"Could not resolve symbol {symbol}, passing through as-is")
    return symbol


def get_continuous_ric(cme_symbol: str, rank: int = 1) -> str:
    """
    Get continuous contract RIC for a CME symbol.

    Args:
        cme_symbol: CME symbol (e.g., 'ZN', 'ZB')
        rank: Contract rank (1=front, 2=second, etc.)

    Returns:
        LSEG continuous RIC (e.g., 'TYc1', 'TYc2')
    """
    symbol_upper = cme_symbol.upper()
    if symbol_upper in ALL_FUTURES_MAPPING:
        lseg_root = ALL_FUTURES_MAPPING[symbol_upper]
        return f"{lseg_root}c{rank}"
    raise InstrumentNotFoundError(f"Unknown CME symbol: {cme_symbol}")


def get_bond_contract_chain(
    symbol: str, start_date: date, end_date: date, *, as_of: date | None = None
) -> list[str]:
    """Enumerate quarterly bond contracts covering a requested history window.

    Include the following delivery quarter because volume can move to it before
    the end of the requested window. Explicit discrete RICs remain singletons.
    Non-bond roots are rejected rather than guessing their delivery schedules.
    """
    mapping = {
        **TREASURY_FUTURES_MAPPING,
        **EUROPEAN_FUTURES_MAPPING,
        **ASIAN_BOND_FUTURES_MAPPING,
    }
    root = mapping.get(symbol.upper())
    if root is None:
        if DELIVERY_PATTERN.fullmatch(symbol):
            return [symbol]
        if CONTINUOUS_RIC_PATTERN.fullmatch(symbol):
            candidate, rank = symbol.rsplit("c", 1)
            if rank != "1":
                raise InstrumentNotFoundError(
                    "Custom continuous building supports front-month roots only"
                )
            if candidate in mapping.values():
                root = candidate
        if root is None:
            raise InstrumentNotFoundError(
                f"No quarterly bond contract schedule for {symbol}"
            )
    first_quarter = start_date.year * 4 + (start_date.month - 1) // 3
    last_quarter = end_date.year * 4 + (end_date.month - 1) // 3 + 1
    as_of = as_of or date.today()
    contracts = []
    for quarter in range(first_quarter, last_quarter + 1):
        year, quarter_index = divmod(quarter, 4)
        contracts.append(delivery_ric(root, year, (quarter_index + 1) * 3, as_of=as_of))
    return contracts


# =============================================================================
# Fetch Functions
# =============================================================================


def _lseg_history_bounds(
    start: date, end: date, granularity: Granularity
) -> tuple[str, str]:
    """Translate inclusive UTC dates to LSEG's interval-specific request bounds."""
    if start > end:
        raise ValueError("start_date must be <= end_date")
    if not granularity.is_intraday:
        # LSEG excludes the start date for calendar intervals.
        return (start - timedelta(days=1)).isoformat(), end.isoformat()
    return f"{start.isoformat()}T00:00:00Z", f"{end.isoformat()}T23:59:59Z"


def _clamp_frame(df: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
    """Restrict one instrument to inclusive UTC dates without mutating the response."""
    if df.empty:
        return df
    index = pd.to_datetime(df.index, utc=True, format="mixed")
    lower = pd.Timestamp(start, tz="UTC")
    upper = pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1)
    df = df.copy(deep=False)
    df.index = index
    return df.loc[(index >= lower) & (index < upper)]


def _call_get_history(
    client: LSEGDataClient,
    *,
    rics: str | list[str],
    start: str | date,
    end: str | date,
    fields: list[str] | None,
    interval: str,
    raise_on_none: bool = False,
    positional_ric: bool = False,
) -> pd.DataFrame:
    """Support legacy injected clients without retrying internal TypeErrors."""
    history = client.get_history
    options: dict[str, Any] = {"fields": fields}
    if raise_on_none:
        side_effect = getattr(history, "side_effect", None)
        target = side_effect if callable(side_effect) else history
        try:
            signature = inspect.signature(target)
        except (TypeError, ValueError):
            pass
        else:
            params = signature.parameters
            variadic = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if "raise_on_none" in params or variadic:
                options["raise_on_none"] = True
            if not variadic and "fields" not in params and fields is None:
                options.pop("fields")
    options.update(start=start, end=end, interval=interval)
    raw = history(rics, **options) if positional_ric else history(rics=rics, **options)
    if raw is None and raise_on_none:
        raise DataRetrievalError(f"No provider response for {rics}")
    return raw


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
    rank = fed_funds.parse_ff_continuous_rank(ric)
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
        Granularity.DAILY: fed_funds.fetch_fed_funds_daily,
        Granularity.HOURLY: fed_funds.fetch_fed_funds_hourly,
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


class _Outage:
    """Tell a provider outage from one bad RIC, to stop asking RIC by RIC.

    ``error`` is set once the session is gone, or once two RICs in a row failed
    after every retry. A failed batch alone may still be one RIC's fault.
    """

    def __init__(self) -> None:
        self.error: Exception | None = None
        self._streak = 0

    def record(self, result: object, *, batch: bool = False) -> None:
        unavailable = isinstance(result, ProviderUnavailableError) and not batch
        self._streak = self._streak + 1 if unavailable else 0
        if isinstance(result, SessionError) or self._streak > 1:
            assert isinstance(result, Exception)
            self.error = result

    def attempt(
        self, fetch: Callable[[], pd.DataFrame], *, batch: bool = False
    ) -> pd.DataFrame | Exception:
        """Fetch, or return the known outage without a request."""
        if self.error is not None:
            return self.error
        result: pd.DataFrame | Exception
        try:
            result = fetch()
        except Exception as exc:
            result = exc
        self.record(result, batch=batch)
        return result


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
    outage = _Outage()

    def get_history(**kwargs: Any) -> pd.DataFrame:
        kwargs["raise_on_none"] = True
        ric = kwargs["rics"]
        result = outage.attempt(
            partial(_call_get_history, client, **kwargs), batch=not isinstance(ric, str)
        )
        if not isinstance(result, Exception):
            return result
        if not isinstance(ric, str):
            raise result
        # Let the strip finish normalizing the other ranks, then restore this error.
        errors[ric] = result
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
        rank = fed_funds.parse_ff_continuous_rank(ric)
        if rank is None:
            regular.append(ric)
        else:
            funds[ric] = rank

    results: dict[str, pd.DataFrame | Exception] = {}
    outage = _Outage()
    for group in (regular, list(funds)):
        for chunk in batched(group, max_batch_size):
            if len(chunk) == 1 or outage.error is not None:
                continue
            try:
                if chunk[0] in funds:
                    strip = _fetch_ff_batch(
                        client,
                        [funds[ric] for ric in chunk],
                        start,
                        end,
                        granularity.value,
                        fed_funds.fetch_fed_funds_strip,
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
                outage.record(exc, batch=True)
                # A single invalid RIC can crash the SDK's whole frame builder.
                logger.warning("Retrying unresolved histories individually: %s", exc)

    for ric in rics:
        if ric not in results:
            results[ric] = outage.attempt(
                partial(fetch_single_history, client, ric, start, end, granularity)
            )
    return {ric: results[ric] for ric in rics}


def fetch_grouped_history[T](
    client: LSEGDataClient,
    requests: Iterable[tuple[T, str, date, date]],
    granularity: Granularity,
    *,
    max_batch_size: int | None = None,
    pending: Callable[[T], bool] | None = None,
    fetch_one: Callable[[T, date, date, Granularity], pd.DataFrame],
) -> Iterator[tuple[T, date, date, pd.DataFrame | Exception]]:
    """Batch matching windows and fan each result out to its requesting owners.

    Check pending just before dispatch so a failed plan can skip later chunks.
    Single requests and unbatched clients use the caller's single-RIC fetcher.
    """
    groups: dict[tuple[date, date, bool], list[tuple[T, str]]] = {}
    for owner, ric, start, end in requests:
        key = start, end, fed_funds.parse_ff_continuous_rank(ric) is not None
        groups.setdefault(key, []).append((owner, ric))

    outage = _Outage()
    for (start, end, _), tasks in groups.items():
        if pending is not None:
            tasks = [(owner, ric) for owner, ric in tasks if pending(owner)]
        if outage.error is not None:
            for owner, _ in tasks:
                yield owner, start, end, outage.error
            continue
        if not tasks:
            continue
        if len(tasks) > 1 and max_batch_size != 1:
            rics = list(dict.fromkeys(ric for _, ric in tasks))
            frames = fetch_batch_history(
                client, rics, start, end, granularity, max_batch_size=max_batch_size
            )
            for owner, ric in tasks:
                outage.record(frames[ric])
                yield owner, start, end, frames[ric]
        else:
            for owner, _ in tasks:
                yield (
                    owner,
                    start,
                    end,
                    outage.attempt(partial(fetch_one, owner, start, end, granularity)),
                )


def _shape_or_aliases(columns: dict[str, str] | None) -> DataShape | dict[str, str]:
    """Recognize legacy column mappings passed to the public fetch API."""
    if columns is None or columns == COLUMN_MAPPING:
        return DataShape.OHLCV
    if columns == QUOTE_COLUMN_MAPPING:
        return DataShape.QUOTE
    if columns == RATE_COLUMN_MAPPING:
        return DataShape.RATE
    if columns == BOND_COLUMN_MAPPING:
        return DataShape.BOND
    return columns


def fetch_timeseries(
    rics: list[str],
    start_date: date,
    end_date: date,
    fields: list[str] | None = None,
    granularity: Granularity = Granularity.DAILY,
    client: LSEGDataClient | None = None,
    column_mapping: dict[str, str] | None = None,
    *,
    data_shape: DataShape | None = None,
    raise_on_none: bool = False,
) -> pd.DataFrame:
    """
    Fetch time series data for one or more RICs.

    This is the core fetch function that uses LSEGDataClient for
    batched requests, retry logic, and input validation.

    Args:
        rics: List of LSEG RIC codes.
        start_date: Start date.
        end_date: End date.
        fields: List of fields to retrieve (default: provider fields).
        granularity: Data granularity.
        client: Optional LSEGDataClient instance (uses singleton if not provided).
        column_mapping: Optional LSEG-to-normalized column mapping.
        data_shape: Shape to normalize using the same aliases as storage.

    Returns:
        DataFrame with DatetimeIndex and requested columns.
        Returns empty DataFrame if no data available.

    Raises:
        DataRetrievalError: If fetch fails after retries.
        DataValidationError: If inputs are invalid.
        SessionError: If LSEG session is not open.
    """
    if not rics:
        return pd.DataFrame()

    # Use singleton client if not provided
    if client is None:
        client = get_client()

    req_start, req_end = _lseg_history_bounds(start_date, end_date, granularity)
    shape = data_shape or _shape_or_aliases(column_mapping)

    # Map granularity to LSEG interval
    interval = GRANULARITY_TO_INTERVAL[granularity]

    def history(request: str | list[str]) -> pd.DataFrame:
        return _call_get_history(
            client,
            rics=[request] if isinstance(request, str) else request,
            start=req_start,
            end=req_end,
            fields=fields,
            interval=interval,
            raise_on_none=raise_on_none or len(rics) > 1,
        )

    def normalize(frame: pd.DataFrame, context: str) -> pd.DataFrame:
        frame = _clamp_frame(frame, start_date, end_date)
        frame = FieldMapper.normalize_frame(frame, shape, keep_extra=True)
        is_ohlcv = shape == DataShape.OHLCV or (
            isinstance(shape, dict)
            and {"open", "high", "low", "close"}.issubset(shape.values())
        )
        if is_ohlcv:
            return _drop_sparse_intraday_ohlcv_rows(
                frame, granularity=granularity, context=context
            )
        return frame

    errors: dict[str, Exception] = {}
    frames = _fetch_raw_histories(
        {ric: ric for ric in rics},
        history,
        on_error=errors.__setitem__,
        prepare=normalize,
    )
    if not frames and errors:
        raise next(iter(errors.values()))
    for ric, exc in errors.items():
        logger.warning("Failed to fetch %s: %s", ric, exc)
    if len(rics) == 1:
        return frames[rics[0]]
    # Stacking avoids reintroducing sparse rows via a wide outer join.
    nonempty = {ric: frame for ric, frame in frames.items() if not frame.empty}
    if not nonempty:
        return pd.DataFrame()
    return pd.concat(nonempty, names=["ric"]).swaplevel()


def _fetch_mapped_history(
    mapping: dict[str, str],
    start: date,
    end: date,
    shape: DataShape,
    client: LSEGDataClient | None,
    granularity: Granularity = Granularity.DAILY,
) -> dict[str, pd.DataFrame]:
    if not mapping:
        return {}
    try:
        df = fetch_timeseries(
            rics=list(dict.fromkeys(mapping.values())),
            start_date=start,
            end_date=end,
            fields=None,
            granularity=granularity,
            client=client,
            data_shape=shape,
            raise_on_none=True,
        )
    except DataRetrievalError as exc:
        logger.error("Failed to fetch history: %s", exc)
        return {}
    frames = _split_multi_ric_response(df, mapping)
    # Keep daily volume observations for roll detection, even on a missing
    # close. An instrument with no writable observation at all is absent.
    required = SHAPES[shape].required
    fields_to_check = (required,) if required else ("mid", "bid", "ask")
    return {
        key: frame
        for key, frame in frames.items()
        if any(name in frame and frame[name].notna().any() for name in fields_to_check)
    }


def _require_daily(granularity: Granularity) -> None:
    if granularity != Granularity.DAILY:
        raise ValueError("OIS, government yields and FRAs support daily data only")


def fetch_futures(
    symbols: list[str],
    start_date: date,
    end_date: date,
    granularity: Granularity = Granularity.DAILY,
    continuous: bool = True,
    client: LSEGDataClient | None = None,
) -> dict[str, pd.DataFrame]:
    """
    Fetch futures time series data.

    Makes a single batched API call for all symbols, then splits results.
    This is more efficient than making individual calls per symbol.

    Args:
        symbols: List of CME symbols (e.g., ['ZN', 'ZB']) or LSEG RICs.
        start_date: Start date.
        end_date: End date.
        granularity: Data granularity.
        continuous: If True, fetch continuous contracts (c1).
        client: Optional LSEGDataClient instance.

    Returns:
        Dict mapping symbol to DataFrame.
    """
    mapping = {
        key: resolve_ric(key, AssetClass.BOND_FUTURES) if continuous else key
        for key in symbols
    }
    return _fetch_mapped_history(
        mapping,
        start_date,
        end_date,
        DataShape.OHLCV,
        client,
        granularity,
    )


def fetch_fx(
    pairs: list[str],
    start_date: date,
    end_date: date,
    granularity: Granularity = Granularity.DAILY,
    client: LSEGDataClient | None = None,
) -> dict[str, pd.DataFrame]:
    """
    Fetch FX spot time series data.

    Makes a single batched API call for all pairs, then splits results.

    Args:
        pairs: List of currency pairs (e.g., ['EURUSD', 'USDJPY']).
        start_date: Start date.
        end_date: End date.
        granularity: Data granularity.
        client: Optional LSEGDataClient instance.

    Returns:
        Dict mapping pair to DataFrame.
    """
    mapping = {key: resolve_ric(key, AssetClass.FX_SPOT) for key in pairs}
    return _fetch_mapped_history(
        mapping,
        start_date,
        end_date,
        DataShape.QUOTE,
        client,
        granularity,
    )


def fetch_ois(
    currency: str,
    tenors: list[str],
    start_date: date,
    end_date: date,
    client: LSEGDataClient | None = None,
    *,
    granularity: Granularity = Granularity.DAILY,
) -> dict[str, pd.DataFrame]:
    """
    Fetch OIS rate time series.

    Makes a single batched API call for all tenors, then splits results.

    Args:
        currency: Currency code (e.g., 'USD', 'EUR').
        tenors: List of tenors (e.g., ['1M', '3M', '1Y', '5Y']).
        start_date: Start date.
        end_date: End date.
        client: Optional LSEGDataClient instance.

    Returns:
        Dict mapping tenor to DataFrame.
    """
    _require_daily(granularity)
    mapping = {key: get_ois_ric(currency, key) for key in tenors}
    return _fetch_mapped_history(
        mapping,
        start_date,
        end_date,
        DataShape.RATE,
        client,
        granularity,
    )


def fetch_treasury_yields(
    tenors: list[str],
    start_date: date,
    end_date: date,
    client: LSEGDataClient | None = None,
    *,
    granularity: Granularity = Granularity.DAILY,
) -> dict[str, pd.DataFrame]:
    """
    Fetch US Treasury yield curve.

    Makes a single batched API call for all tenors, then splits results.

    Args:
        tenors: List of tenors (e.g., ['1M', '3M', '2Y', '10Y', '30Y']).
        start_date: Start date.
        end_date: End date.
        client: Optional LSEGDataClient instance.

    Returns:
        Dict mapping tenor to DataFrame.
    """
    _require_daily(granularity)
    mapping = {key: get_treasury_yield_ric(key) for key in tenors}
    return _fetch_mapped_history(
        mapping,
        start_date,
        end_date,
        DataShape.BOND,
        client,
        granularity,
    )


def parse_govt_yield_symbol(symbol: str) -> tuple[str, str, str, str]:
    """
    Parse a government-yield symbol into country, tenor, storage symbol, and RIC.

    Supported inputs:
    - ``10Y`` / ``2Y`` / ``30Y`` (defaults to US Treasury shorthand)
    - ``US10Y`` / ``US10YT``
    - ``DE10Y`` / ``DE10YT``
    - ``GB10Y`` / ``GB10YT``
    """
    symbol_upper = symbol.upper()
    match = GOVT_YIELD_SYMBOL_PATTERN.match(symbol_upper)
    if not match:
        raise InstrumentNotFoundError(f"Unsupported government yield symbol: {symbol}")

    country = match.group("country") or "US"
    tenor = match.group("tenor")
    storage_symbol = f"{country}{tenor}T"
    ric = (
        get_treasury_yield_ric(tenor)
        if country == "US"
        else get_govt_yield_ric(country, tenor)
    )
    return country, tenor, storage_symbol, ric


def fetch_govt_yields(
    symbols: list[str],
    start_date: date,
    end_date: date,
    client: LSEGDataClient | None = None,
    *,
    granularity: Granularity = Granularity.DAILY,
) -> dict[str, pd.DataFrame]:
    """
    Fetch government yields for one or more explicit country/tenor symbols.

    Examples:
    - ``10Y`` -> US 10Y Treasury (stored as ``US10YT``)
    - ``DE10Y`` -> German 10Y Bund yield
    - ``GB30YT`` -> UK 30Y Gilt yield
    """
    _require_daily(granularity)
    mapping = {}
    for symbol in symbols:
        _, _, key, ric = parse_govt_yield_symbol(symbol)
        mapping[key] = ric
    return _fetch_mapped_history(mapping, start_date, end_date, DataShape.BOND, client)


def fetch_fras(
    currency: str,
    tenors: list[str],
    start_date: date,
    end_date: date,
    client: LSEGDataClient | None = None,
    *,
    granularity: Granularity = Granularity.DAILY,
) -> dict[str, pd.DataFrame]:
    """
    Fetch Forward Rate Agreement rates.

    Makes a single batched API call for all tenors, then splits results.

    Args:
        currency: Currency code (e.g., 'USD').
        tenors: List of FRA tenors (e.g., ['1X4', '3X6']).
        start_date: Start date.
        end_date: End date.
        client: Optional LSEGDataClient instance.

    Returns:
        Dict mapping tenor to DataFrame.
    """
    _require_daily(granularity)
    mapping = {key: get_fra_ric(currency, key) for key in tenors}
    return _fetch_mapped_history(
        mapping,
        start_date,
        end_date,
        DataShape.RATE,
        client,
        granularity,
    )


# =============================================================================
# Column Normalization
# =============================================================================


def _normalize_columns(
    df: pd.DataFrame,
    column_mapping: dict[str, str] | None = None,
) -> pd.DataFrame:
    """Normalize a legacy mapping while preserving unrecognized provider fields."""
    return FieldMapper.normalize_frame(
        df,
        _shape_or_aliases(column_mapping),
        keep_extra=True,
    )


def _drop_sparse_intraday_ohlcv_rows(
    df: pd.DataFrame,
    *,
    granularity: Granularity,
    context: str | None = None,
) -> pd.DataFrame:
    """Keep daily volume for roll detection but omit intraday bars without prices."""
    if df.empty or not granularity.is_intraday:
        return df

    prices = df.columns.intersection(["close", "mid", "settle", "last"])
    missing_close = df[prices].isna().all(axis=1)
    if not missing_close.any():
        return df

    dropped = int(missing_close.sum())
    context_suffix = f" for {context}" if context else ""
    logger.warning(
        "Dropping %s sparse intraday OHLCV rows without usable close%s",
        dropped,
        context_suffix,
    )
    return df.loc[~missing_close].copy()


def _fetch_raw_histories(
    mapping: dict[str, str],
    fetch: Callable[[str | list[str]], pd.DataFrame],
    *,
    on_error: Callable[[str, Exception], None] | None = None,
    prepare: Callable[[pd.DataFrame, str], pd.DataFrame] | None = None,
) -> dict[str, pd.DataFrame]:
    """Split compatible histories, retrying failed or unidentified RICs alone."""
    frames: dict[str, pd.DataFrame] = {}
    outage = _Outage()
    if len(mapping) > 1:
        try:
            batch = fetch(list(dict.fromkeys(mapping.values())))
            if not batch.empty:
                split = _split_multi_ric_response(batch, mapping)
                for key, frame in split.items():
                    if prepare:
                        frame = prepare(frame, key)
                    if not frame.empty:
                        frames[key] = frame
        except Exception as exc:
            outage.record(exc, batch=True)
            logger.warning("Retrying history individually after batch failure: %s", exc)

    def fetch_alone(key: str, ric: str) -> pd.DataFrame:
        frame = fetch(ric)
        if (
            isinstance(frame.columns, pd.MultiIndex)
            or isinstance(frame.index, pd.MultiIndex)
            or "Instrument" in frame
        ):
            frame = _split_multi_ric_response(frame, {key: ric}).get(
                key, pd.DataFrame()
            )
        return prepare(frame, key) if prepare and not frame.empty else frame

    results = {}
    for key, ric in mapping.items():
        if key in frames:
            results[key] = frames[key]
            continue
        result = outage.attempt(partial(fetch_alone, key, ric))
        if not isinstance(result, Exception):
            results[key] = result
        elif on_error is None:
            raise result
        else:
            on_error(key, result)
    return results


def _split_multi_ric_response(
    df: pd.DataFrame,
    key_to_ric: dict[str, str],
) -> dict[str, pd.DataFrame]:
    """
    Split a multi-RIC response DataFrame into individual DataFrames.

    LSEG API returns different formats depending on request:
    - Single RIC: Simple DataFrame with date index
    - Multiple RICs: DataFrame with 'Instrument' column or MultiIndex

    Args:
        df: Combined DataFrame from LSEG API.
        key_to_ric: Mapping from user key (symbol/pair/tenor) to RIC.

    Returns:
        Dict mapping user key to individual DataFrame.
    """
    if df.empty:
        return {}

    frames: dict[str, pd.DataFrame]
    if isinstance(df.columns, pd.MultiIndex):
        frames = {
            str(ric): df.iloc[:, positions].droplevel(0, axis=1)
            for ric, positions in df.columns.to_series()
            .groupby(level=0, sort=False)
            .indices.items()
        }
    elif "Instrument" in df.columns:
        frames = {
            str(ric): group.drop(columns="Instrument")
            for ric, group in df.groupby("Instrument", sort=False, observed=True)
        }
    elif isinstance(df.index, pd.MultiIndex):
        frames = {
            str(ric): group.droplevel(1)
            for ric, group in df.groupby(level=1, sort=False, observed=True)
        }
    elif len(set(key_to_ric.values())) == 1:
        frames = {next(iter(key_to_ric.values())): df}
    else:
        raise DataRetrievalError("Multi-RIC response has no instrument identifiers")

    frames = {ric: frame.dropna(how="all") for ric, frame in frames.items()}
    return {
        key: frames[ric]
        for key, ric in key_to_ric.items()
        if ric in frames and not frames[ric].empty
    }
