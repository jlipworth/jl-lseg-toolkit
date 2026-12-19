"""
Fed Funds futures extraction from LSEG.

Provides functions for fetching Fed Funds futures data and storing it
with discrete contract labels and implied rates.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from datetime import date
from typing import TYPE_CHECKING

import pandas as pd

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries._contracts import validate_ff_rank
from lseg_toolkit.timeseries.calendars import get_lseg_cme_session_dates
from lseg_toolkit.timeseries.enums import Granularity
from lseg_toolkit.timeseries.rolling import label_continuous_data
from lseg_toolkit.timeseries.stir_futures.contracts import (
    get_continuous_rank_contract,
    get_continuous_ric,
)

if TYPE_CHECKING:
    from lseg_toolkit.timeseries.client import LSEGDataClient

logger = logging.getLogger(__name__)

# Default fields for Fed Funds futures
# OPINT_1 = Open interest, IMP_YIELD = Implied yield (100 - price)
FF_DAILY_FIELDS = ["SETTLE", "OPINT_1", "ACVOL_UNS"]
FF_HOURLY_FIELDS = ["BID", "ASK", "TRDPRC_1", "HIGH_1", "LOW_1"]
FF_CONTINUOUS_SYMBOL_PATTERN = re.compile(
    r"^FF_CONTINUOUS(?:_([1-9]\d?))?$", re.IGNORECASE
)
FF_CONTINUOUS_RIC_PATTERN = re.compile(r"^FFc([1-9]\d?)$", re.IGNORECASE)


def get_ff_display_name(rank: int) -> str:
    """Return the display name shared by scheduler and pipeline registration."""
    name = "30-Day Fed Funds Continuous"
    return name if rank == 1 else f"{name} Rank {rank}"


def get_ff_continuous_symbol(rank: int = 1) -> str:
    """Return the canonical internal symbol for a Fed Funds continuous rank."""
    rank = validate_ff_rank(rank)
    return "FF_CONTINUOUS" if rank == 1 else f"FF_CONTINUOUS_{rank}"


def _get_rank_ric(rank: int) -> str:
    """Get the LSEG continuous RIC for a Fed Funds rank."""
    return get_continuous_ric("FF", month=rank)


def parse_ff_continuous_rank(symbol: str) -> int | None:
    """
    Parse a Fed Funds continuous rank from an internal symbol or LSEG RIC.

    Supported inputs:
    - FF_CONTINUOUS
    - FF_CONTINUOUS_2
    - FF
    - ZQ
    - FFc3
    """
    symbol_upper = symbol.upper()
    if symbol_upper in {"FF", "ZQ"}:
        return 1

    symbol_match = FF_CONTINUOUS_SYMBOL_PATTERN.match(symbol_upper)
    if symbol_match:
        return int(symbol_match.group(1) or 1)

    ric_match = FF_CONTINUOUS_RIC_PATTERN.match(symbol)
    if ric_match:
        return int(ric_match.group(1))

    return None


def _drop_rows_without_close(df: pd.DataFrame, ric: str) -> pd.DataFrame:
    """Drop rows that still lack any usable close/price value."""
    if "close" not in df.columns:
        return df.iloc[:0]

    missing_close = df["close"].isna()
    if not missing_close.any():
        return df

    dropped = int(missing_close.sum())
    logger.warning(f"Dropping {dropped} {ric} rows without usable close price")
    return df.loc[~missing_close].copy()


_FIELD_NAMES = {
    "opint_1": "open_interest",
    "acvol_uns": "volume",
    "trdprc_1": "last",
    "high_1": "high",
    "low_1": "low",
}


def _normalize_rank(
    frame: pd.DataFrame,
    rank: int,
    interval: str,
    label_contracts: bool,
    compute_implied_rate: bool,
) -> pd.DataFrame:
    """Label each rank by its trading session and derive a usable bar price."""
    ric = _get_rank_ric(rank)
    if frame.empty:
        logger.warning("No %s data returned for %s", interval, ric)
        return frame

    df = frame.set_axis(frame.columns.str.lower(), axis=1).rename(columns=_FIELD_NAMES)
    if interval == "daily":
        df["session_date"] = pd.to_datetime(df.index).date
        price = "settle"
    else:
        if "bid" in df and "ask" in df:
            df["mid"] = (df["bid"] + df["ask"]) / 2
        df["session_date"] = get_lseg_cme_session_dates(df.index)
        # Prefer a complete quote, falling back to the trade for that bar.
        if "mid" in df:
            df["close"] = df["mid"].fillna(df["last"]) if "last" in df else df["mid"]
        elif "last" in df:
            df["close"] = df["last"]
        price = "close"

    if compute_implied_rate and price in df:
        df["implied_rate"] = 100.0 - df[price]
    if interval == "daily" and "close" not in df and "settle" in df:
        df["close"] = df["settle"]
    df = _drop_rows_without_close(df, ric)
    if label_contracts:
        df = label_continuous_data(
            df, lambda day: get_continuous_rank_contract("FF", day, rank=rank)
        )
    return df


def fetch_fed_funds_daily(
    client: LSEGDataClient,
    start: str | date,
    end: str | date,
    rank: int = 1,
    label_contracts: bool = True,
    compute_implied_rate: bool = True,
) -> pd.DataFrame:
    """Fetch daily Fed Funds history with session dates and rank labels."""
    return fetch_fed_funds_strip(
        client, start, end, [rank], "daily", label_contracts, compute_implied_rate
    )[_get_rank_ric(rank)]


def fetch_fed_funds_hourly(
    client: LSEGDataClient,
    start: str | date,
    end: str | date,
    rank: int = 1,
    label_contracts: bool = True,
    compute_implied_rate: bool = True,
) -> pd.DataFrame:
    """Fetch hourly Fed Funds history with session dates and rank labels."""
    return fetch_fed_funds_strip(
        client, start, end, [rank], "hourly", label_contracts, compute_implied_rate
    )[_get_rank_ric(rank)]


def fetch_fed_funds_strip(
    client: LSEGDataClient,
    start: str | date,
    end: str | date,
    ranks: Iterable[int] = range(1, 13),
    interval: str = "daily",
    label_contracts: bool = True,
    compute_implied_rate: bool = True,
) -> dict[str, pd.DataFrame]:
    """
    Fetch a strip of Fed Funds continuous ranks.

    Fetch all requested RICs together, preserving rank order. Retry individual
    RICs if the provider rejects the batch or omits an instrument. Individual
    request failures propagate as they do for single-rank extraction.
    """
    # Fetch dispatch also uses these rank-specific extractors.
    from lseg_toolkit.timeseries import fetch

    if interval not in ("daily", "hourly"):
        raise ValueError(f"Unsupported interval '{interval}'. Use 'daily' or 'hourly'.")

    by_ric = {_get_rank_ric(rank): rank for rank in ranks}
    fields = FF_DAILY_FIELDS if interval == "daily" else FF_HOURLY_FIELDS
    granularity = Granularity.DAILY if interval == "daily" else Granularity.HOURLY
    start_date = (
        date.fromisoformat(start)
        if isinstance(start, str) and "T" not in start
        else start
    )
    end_date = (
        date.fromisoformat(end) if isinstance(end, str) and "T" not in end else end
    )
    if isinstance(start_date, date) and isinstance(end_date, date):
        req_start: str | date
        req_end: str | date
        req_start, req_end = fetch._lseg_history_bounds(
            start_date, end_date, granularity
        )
    else:
        req_start, req_end = start, end

    def history(rics: str | list[str]) -> pd.DataFrame:
        frame = fetch._call_get_history(
            client,
            rics=rics,
            start=req_start,
            end=req_end,
            fields=fields,
            interval=interval,
            raise_on_none=isinstance(rics, list) and len(rics) > 1,
        )
        if frame is None:
            raise DataRetrievalError(f"No provider response for {rics}")
        return frame

    frames = fetch._fetch_raw_histories({ric: ric for ric in by_ric}, history)
    normalized = {
        ric: _normalize_rank(
            frame, by_ric[ric], interval, label_contracts, compute_implied_rate
        )
        for ric, frame in frames.items()
    }
    if isinstance(start_date, date) and isinstance(end_date, date):
        return {
            ric: fetch._clamp_frame(frame, start_date, end_date)
            for ric, frame in normalized.items()
        }
    return normalized


def extract_contract_life_from_strip(
    strip_data: dict[str, pd.DataFrame],
    contract_code: str,
) -> pd.DataFrame:
    """
    Reconstruct the life of one discrete FF contract from rank-series data.

    Args:
        strip_data: Mapping of continuous symbol/RIC -> DataFrame.
        contract_code: Discrete contract code to extract (e.g. ``FFZ24``).

    Returns:
        Concatenated DataFrame containing all rows whose ``source_contract``
        matches ``contract_code``, sorted by timestamp/index. Adds a
        ``continuous_symbol`` column so callers can see which rank each
        segment came from.
    """
    segments: list[pd.DataFrame] = []

    for continuous_symbol, df in strip_data.items():
        if df.empty or "source_contract" not in df.columns:
            continue

        segment = df[df["source_contract"] == contract_code].copy()
        if segment.empty:
            continue

        segment["continuous_symbol"] = continuous_symbol
        segments.append(segment)

    if not segments:
        return pd.DataFrame()

    result = pd.concat(segments).sort_index()
    if result.index.has_duplicates:
        result = result[~result.index.duplicated(keep="last")]
    return result


def prepare_for_storage(
    df: pd.DataFrame,
    instrument_id: int,
    granularity: str = "daily",
) -> pd.DataFrame:
    """
    Prepare Fed Funds DataFrame for storage in timeseries_ohlcv table.

    Args:
        df: DataFrame from fetch_fed_funds_daily or fetch_fed_funds_hourly.
        instrument_id: The instrument ID from instruments table.
        granularity: "daily" or "hourly".

    Returns:
        DataFrame ready for insertion with columns matching timeseries_ohlcv schema.
    """
    result = df.copy()

    # Add required columns
    result["instrument_id"] = instrument_id
    result["granularity"] = granularity

    # Rename index to ts
    result = result.reset_index()
    if "Date" in result.columns:
        result = result.rename(columns={"Date": "ts"})
    elif "date" in result.columns:
        result = result.rename(columns={"date": "ts"})
    elif result.columns[0] not in ["ts", "instrument_id", "granularity"]:
        # Assume first column is the timestamp
        result = result.rename(columns={result.columns[0]: "ts"})

    # Ensure ts is timezone-aware
    result["ts"] = pd.to_datetime(result["ts"])
    if result["ts"].dt.tz is None:
        result["ts"] = result["ts"].dt.tz_localize("UTC")

    # Select columns that exist in schema
    schema_columns = [
        "instrument_id",
        "ts",
        "session_date",
        "granularity",
        "open",
        "high",
        "low",
        "close",
        "settle",
        "volume",
        "open_interest",
        "bid",
        "ask",
        "mid",
        "implied_rate",
        "source_contract",
    ]

    # Keep only columns that exist in both df and schema
    available = [c for c in schema_columns if c in result.columns]
    result = result[available]

    return result
