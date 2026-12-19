"""
LSEG data fetch layer for time series extraction.

Provides functions to fetch time series data from LSEG Data Library.
Uses LSEGDataClient for batched requests, retry logic, and input validation.
"""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import pandas as pd

from lseg_toolkit.exceptions import DataRetrievalError, InstrumentNotFoundError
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
from lseg_toolkit.timeseries.enums import AssetClass, Granularity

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
    from lseg_toolkit.timeseries.fed_funds import parse_ff_continuous_rank

    symbol_upper = symbol.upper()
    rank = parse_ff_continuous_rank(symbol_upper)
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
        ric = delivery_ric(root, year, (quarter_index + 1) * 3)
        # Expired LSEG futures retain both year digits plus a decade suffix.
        # Only label definitely expired delivery months; current-month contracts
        # may still be trading and must keep their live RIC.
        if (year, (quarter_index + 1) * 3) < (as_of.year, as_of.month):
            ric += f"^{year // 10 % 10}"
        contracts.append(ric)
    return contracts


def get_discrete_ric(cme_symbol: str, month_code: str, year: int) -> str:
    """
    Get discrete contract RIC for a CME symbol.

    Args:
        cme_symbol: CME symbol (e.g., 'ZN', 'ZB')
        month_code: Futures month code (H, M, U, Z)
        year: One- or two-digit year

    Returns:
        LSEG discrete RIC (e.g., 'TYH5', 'TYM26')
    """
    symbol_upper = cme_symbol.upper()
    if symbol_upper in ALL_FUTURES_MAPPING:
        lseg_root = ALL_FUTURES_MAPPING[symbol_upper]
        return f"{lseg_root}{month_code}{year % 100}"
    raise InstrumentNotFoundError(f"Unknown CME symbol: {cme_symbol}")


# =============================================================================
# Fetch Functions
# =============================================================================


def _lseg_history_bounds(
    start: date, end: date, granularity: Granularity
) -> tuple[str, str]:
    """Translate inclusive UTC dates to LSEG's interval-specific request bounds."""
    if start > end:
        raise ValueError("start_date must be <= end_date")
    if granularity in (Granularity.DAILY, Granularity.WEEKLY, Granularity.MONTHLY):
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
    raw = history(rics=rics, start=start, end=end, interval=interval, **options)
    if raw is None and raise_on_none:
        raise DataRetrievalError(f"No provider response for {rics}")
    return raw


def fetch_timeseries(
    rics: list[str],
    start_date: date,
    end_date: date,
    fields: list[str] | None = None,
    granularity: Granularity = Granularity.DAILY,
    client: LSEGDataClient | None = None,
    column_mapping: dict[str, str] | None = None,
    *,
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
    if column_mapping is None:
        column_mapping = COLUMN_MAPPING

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
        frame = _normalize_columns(frame, column_mapping)
        frame = _fill_missing_bond_yields(frame, column_mapping)
        if column_mapping in (RATE_COLUMN_MAPPING, QUOTE_COLUMN_MAPPING):
            target = "rate" if column_mapping == RATE_COLUMN_MAPPING else "mid"
            if "bid" in frame and "ask" in frame:
                midpoint = (
                    pd.to_numeric(frame["bid"]) + pd.to_numeric(frame["ask"])
                ) / 2
                frame[target] = (
                    pd.to_numeric(frame[target]).astype("Float64").fillna(midpoint)
                    if target in frame
                    else midpoint
                )
        return _drop_sparse_intraday_ohlcv_rows(
            frame,
            granularity=granularity,
            column_mapping=column_mapping,
            context=context,
        )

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
    columns: dict[str, str],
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
            column_mapping=columns,
            raise_on_none=True,
        )
    except DataRetrievalError as exc:
        logger.error("Failed to fetch history: %s", exc)
        return {}
    frames = _split_multi_ric_response(df, mapping)
    # Keep daily volume observations for roll detection, even on a missing
    # close. An instrument with no writable observation at all is absent.
    if columns == COLUMN_MAPPING:
        fields_to_check: tuple[str, ...] = ("close", "settle", "mid", "last")
    elif columns == BOND_COLUMN_MAPPING:
        fields_to_check = ("yield", "yield_bid")
    elif columns == RATE_COLUMN_MAPPING:
        fields_to_check = ("rate", "bid")
    else:
        fields_to_check = ("mid", "bid", "ask")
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
        COLUMN_MAPPING,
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
        QUOTE_COLUMN_MAPPING,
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
        RATE_COLUMN_MAPPING,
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
        BOND_COLUMN_MAPPING,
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
    return _fetch_mapped_history(
        mapping, start_date, end_date, BOND_COLUMN_MAPPING, client
    )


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
        RATE_COLUMN_MAPPING,
        client,
        granularity,
    )


# =============================================================================
# Contract Chain (for roll detection)
# =============================================================================


def get_contract_chain(
    cme_symbol: str,
    num_contracts: int = 4,
    client: LSEGDataClient | None = None,
) -> list[dict]:
    """
    Get active contract chain for a futures symbol.

    Args:
        cme_symbol: CME symbol (e.g., 'ZN')
        num_contracts: Number of contracts to retrieve.
        client: Optional LSEGDataClient instance.

    Returns:
        List of dicts with contract info:
        - ric: LSEG RIC
        - expiry_date: Expiration date
        - name: Display name

    Raises:
        DataRetrievalError: If fetch fails.
    """
    if client is None:
        client = get_client()

    # Get continuous contract RICs
    rics = [get_continuous_ric(cme_symbol, i + 1) for i in range(num_contracts)]

    df = client.get_data(
        rics=rics,
        fields=["DSPLY_NAME", "EXPIR_DATE", "SETTLE", "OPINT_1"],
    )

    if df.empty:
        raise DataRetrievalError(f"No contract chain data for {cme_symbol}")

    contracts = []
    for ric in rics:
        row = (
            df[df["Instrument"] == ric] if "Instrument" in df.columns else df.loc[[ric]]
        )
        if not row.empty:
            contracts.append(
                {
                    "ric": ric,
                    "name": row["DSPLY_NAME"].iloc[0] if "DSPLY_NAME" in row else "",
                    "expiry_date": row["EXPIR_DATE"].iloc[0]
                    if "EXPIR_DATE" in row
                    else None,
                    "settle": row["SETTLE"].iloc[0] if "SETTLE" in row else None,
                    "open_interest": row["OPINT_1"].iloc[0]
                    if "OPINT_1" in row
                    else None,
                }
            )

    return contracts


def get_contract_specs(
    ric: str,
    client: LSEGDataClient | None = None,
) -> dict:
    """
    Get contract specifications for a single RIC.

    Args:
        ric: LSEG RIC code.
        client: Optional LSEGDataClient instance.

    Returns:
        Dict with contract specs.
    """
    if client is None:
        client = get_client()

    try:
        df = client.get_data(
            rics=[ric],
            fields=[
                "DSPLY_NAME",
                "EXPIR_DATE",
                "SETTLE",
                "OPINT_1",
                "ACVOL_1",
                "CF_LAST",
            ],
        )

        if df.empty:
            return {}

        row = df.iloc[0]
        return {
            "ric": ric,
            "name": row.get("DSPLY_NAME"),
            "expiry_date": row.get("EXPIR_DATE"),
            "settle": row.get("SETTLE"),
            "open_interest": row.get("OPINT_1"),
            "volume": row.get("ACVOL_1"),
            "last_price": row.get("CF_LAST"),
        }
    except DataRetrievalError as e:
        logger.error(f"Failed to get specs for {ric}: {e}")
        return {}


# =============================================================================
# Column Normalization
# =============================================================================


def _normalize_columns(
    df: pd.DataFrame,
    column_mapping: dict[str, str] | None = None,
) -> pd.DataFrame:
    """
    Normalize LSEG column names to standard format.

    Args:
        df: DataFrame with LSEG column names.
        column_mapping: Mapping from LSEG field names to normalized columns.

    Returns:
        DataFrame with normalized column names.
    """
    if df.empty:
        return df

    if column_mapping is None:
        column_mapping = COLUMN_MAPPING

    # Canonical columns take precedence, followed by mapping insertion order.
    # Use positions because even the source labels can be duplicated.
    priority = {name: i for i, name in enumerate(column_mapping)}
    groups: dict[str, list[tuple[int, int]]] = {}
    for i, col in enumerate(df.columns):
        source = col.upper() if isinstance(col, str) else col
        target = column_mapping.get(source, col)
        groups.setdefault(target, []).append((priority.get(source, -1), i))

    if len(groups) == len(df.columns):
        return df.set_axis(list(groups), axis=1)

    result: dict[str, pd.Series] = {}
    for target, positions in groups.items():
        first, *rest = sorted(positions)
        values = df.iloc[:, first[1]]
        for _, pos in rest:
            # Stacked RICs can share timestamps. Coalesce by row position.
            values = (
                values.reset_index(drop=True)
                .combine_first(df.iloc[:, pos].reset_index(drop=True))
                .set_axis(df.index)
            )
        result[target] = values
    return pd.DataFrame(result, index=df.index)


def _fill_missing_bond_yields(
    df: pd.DataFrame,
    column_mapping: dict[str, str] | None = None,
) -> pd.DataFrame:
    """
    Fill normalized bond yield fields when vendor history omits MID_YLD_1.

    Recent US Treasury `=RRPS` history can return populated bid/ask yield
    fields (`B_YLD_1`, `A_YLD_1`, plus open/high/low yields) while leaving
    `MID_YLD_1` null. After normalization those become `yield_bid`,
    `yield_ask`, `open_yield`, `yield_high`, and `yield_low`.

    For bond-shaped data, derive `yield` from the bid/ask midpoint when it is
    otherwise missing, keeping downstream storage and round-trip behavior
    stable despite LSEG's inconsistent field population.
    """
    if df.empty:
        return df

    if column_mapping is None:
        column_mapping = COLUMN_MAPPING

    normalized_targets = set(column_mapping.values())
    is_bond_shape = "yield" in normalized_targets and "open_price" in normalized_targets
    if not is_bond_shape:
        return df

    if "yield" not in df.columns:
        df["yield"] = pd.Series(pd.NA, index=df.index, dtype="Float64")
    else:
        df["yield"] = pd.to_numeric(df["yield"], errors="coerce").astype("Float64")

    if "yield_bid" in df.columns and "yield_ask" in df.columns:
        yield_bid = pd.to_numeric(df["yield_bid"], errors="coerce")
        yield_ask = pd.to_numeric(df["yield_ask"], errors="coerce")
        missing_yield = df["yield"].isna()
        if missing_yield.any():
            midpoint = ((yield_bid + yield_ask) / 2).astype("Float64")
            df.loc[missing_yield, "yield"] = midpoint.loc[missing_yield]

    if "yield" in df.columns and "SEC_YLD_1" in df.columns:
        missing_yield = df["yield"].isna()
        if missing_yield.any():
            secondary_yield = pd.to_numeric(df["SEC_YLD_1"], errors="coerce").astype(
                "Float64"
            )
            df.loc[missing_yield, "yield"] = secondary_yield.loc[missing_yield]

    return df


def _drop_sparse_intraday_ohlcv_rows(
    df: pd.DataFrame,
    *,
    granularity: Granularity,
    column_mapping: dict[str, str] | None = None,
    context: str | None = None,
) -> pd.DataFrame:
    """
    Drop intraday OHLCV rows that do not contain any usable close/price.

    LSEG intraday futures can emit sparse volume-only bars where the bar exists
    for a time bucket but all price fields are null. Those rows are not usable
    as OHLCV observations and previously made it all the way to storage, where
    they were skipped as a last-resort safeguard.

    We now drop them earlier in the fetch path for intraday OHLCV data while
    keeping the storage-layer skip as defense in depth.
    """
    if df.empty or granularity == Granularity.DAILY:
        return df

    if column_mapping is None:
        column_mapping = COLUMN_MAPPING

    normalized_targets = set(column_mapping.values())
    is_ohlcv_shape = {"open", "high", "low", "close"}.issubset(normalized_targets)

    if not is_ohlcv_shape:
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
            logger.warning("Retrying history individually after batch failure: %s", exc)

    results = {}
    for key, ric in mapping.items():
        if key in frames:
            results[key] = frames[key]
            continue
        try:
            frame = fetch(ric)
            if (
                isinstance(frame.columns, pd.MultiIndex)
                or isinstance(frame.index, pd.MultiIndex)
                or "Instrument" in frame
            ):
                frame = _split_multi_ric_response(frame, {key: ric}).get(
                    key, pd.DataFrame()
                )
            results[key] = prepare(frame, key) if prepare and not frame.empty else frame
        except Exception as exc:
            if on_error is None:
                raise
            on_error(key, exc)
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
