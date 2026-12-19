"""
Time series data reading operations for TimescaleDB storage.

This module provides functions for loading time series data from the database,
with support for all data shapes (OHLCV, Quote, Rate, Bond, Fixing).
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
import psycopg

from lseg_toolkit.exceptions import StorageError
from lseg_toolkit.timeseries.enums import DataShape, Granularity

from .instruments import get_instrument as get_instrument
from .queries import Queries
from .types import SHAPES


def _resolve(
    conn: psycopg.Connection[dict[str, Any]],
    symbol: str,
    granularity: Granularity,
    shape: DataShape | None,
    instrument_id: int | None = None,
) -> tuple[int, DataShape] | None:
    if shape is not None:
        SHAPES[shape].validate(granularity)
        if instrument_id is not None:
            return instrument_id, shape
    with conn.cursor() as cur:
        cur.execute(*Queries.get_instrument_with_shape(symbol))
        row = cur.fetchone()
    if not row:
        return None
    shape = shape or DataShape(row["data_shape"] or DataShape.OHLCV)
    SHAPES[shape].validate(granularity)
    return row["id"], shape


def load_timeseries(
    conn: psycopg.Connection[dict[str, Any]],
    symbol: str,
    start_date: date | None = None,
    end_date: date | None = None,
    granularity: Granularity = Granularity.DAILY,
    data_shape: DataShape | None = None,
    *,
    instrument_id: int | None = None,
) -> pd.DataFrame:
    """Load inclusive UTC days. Supply both ID and shape to skip metadata lookup."""
    try:
        resolved = _resolve(conn, symbol, granularity, data_shape, instrument_id)
        if resolved is None:
            return pd.DataFrame()
        ident, shape = resolved
        query, params = Queries.observations(
            shape, ident, granularity, start_date, end_date, timestamps_only=False
        )
        key = SHAPES[shape].time_key
        frame = _execute_to_dataframe(
            conn, query, params, key, "date" if key == "date" else "timestamp"
        )
        if not frame.empty:
            frame.index = pd.to_datetime(frame.index, utc=key == "ts")
        return frame
    except psycopg.Error as e:
        raise StorageError(f"Failed to load time series for {symbol}: {e}") from e


def load_timestamps(
    conn: psycopg.Connection[dict[str, Any]],
    symbol: str,
    start_date: date | None = None,
    end_date: date | None = None,
    granularity: Granularity = Granularity.DAILY,
    data_shape: DataShape | None = None,
    *,
    instrument_id: int | None = None,
) -> pd.DatetimeIndex:
    """Read only UTC observation keys for schedule and gap checks."""
    try:
        resolved = _resolve(conn, symbol, granularity, data_shape, instrument_id)
        if resolved is None:
            return pd.DatetimeIndex([], tz="UTC")
        ident, shape = resolved
        key = SHAPES[shape].time_key
        with conn.cursor() as cur:
            cur.execute(
                *Queries.observations(
                    shape,
                    ident,
                    granularity,
                    start_date,
                    end_date,
                    timestamps_only=True,
                )
            )
            return pd.DatetimeIndex(
                pd.to_datetime([r[key] for r in cur.fetchall()], utc=True), name=key
            )
    except psycopg.Error as e:
        raise StorageError(f"Failed to load timestamps for {symbol}: {e}") from e


def get_data_range(
    conn: psycopg.Connection[dict[str, Any]],
    symbol: str,
    granularity: Granularity = Granularity.DAILY,
    data_shape: DataShape | None = None,
) -> tuple[date | None, date | None]:
    """Get the inclusive UTC date range of stored data."""
    resolved = _resolve(conn, symbol, granularity, data_shape)
    if resolved is None:
        return None, None
    ident, shape = resolved
    params: list = [ident]
    if "granularity" in SHAPES[shape].keys:
        params.append(granularity.value)
    with conn.cursor() as cur:
        cur.execute(Queries.get_date_range(shape), params)
        row = cur.fetchone()
    return (row["min"], row["max"]) if row else (None, None)


def _execute_to_dataframe(
    conn: psycopg.Connection[dict[str, Any]],
    query: str,
    params: list,
    index_col: str = "ts",
    index_name: str = "timestamp",
) -> pd.DataFrame:
    """Execute query and return DataFrame with index."""
    with conn.cursor() as cur:
        cur.execute(query, params)
        columns = [desc[0] for desc in (cur.description or [])]
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows, columns=columns or None)
    if index_col in df.columns:
        df.set_index(index_col, inplace=True)
        df.index.name = index_name
    return df


def get_data_coverage(conn: psycopg.Connection[dict[str, Any]]) -> pd.DataFrame:
    """
    Get data coverage summary from the view.

    Args:
        conn: Database connection.

    Returns:
        DataFrame with coverage information.
    """
    return _execute_to_dataframe(
        conn,
        "SELECT * FROM data_coverage ORDER BY symbol",
        [],
        index_col="symbol",
        index_name="symbol",
    )


def get_instrument_by_id(
    conn: psycopg.Connection[dict[str, Any]], instrument_id: int
) -> dict | None:
    """
    Get instrument details by ID.

    Args:
        conn: Database connection.
        instrument_id: Instrument ID.

    Returns:
        Dict with instrument details or None if not found.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, symbol, name, asset_class, data_shape, lseg_ric,
                   exchange, currency, description, created_at, updated_at
            FROM instruments
            WHERE id = %s
            """,
            [instrument_id],
        )
        result = cur.fetchone()

    return dict(result) if result else None


def list_instruments(
    conn: psycopg.Connection[dict[str, Any]],
    asset_class: str | None = None,
    data_shape: str | None = None,
) -> pd.DataFrame:
    """
    List all instruments, optionally filtered.

    Args:
        conn: Database connection.
        asset_class: Filter by asset class.
        data_shape: Filter by data shape.

    Returns:
        DataFrame with instrument list.
    """
    query = "SELECT id, symbol, name, asset_class, data_shape, lseg_ric FROM instruments WHERE 1=1"
    params: list = []

    if asset_class:
        query += " AND asset_class = %s"
        params.append(asset_class)
    if data_shape:
        query += " AND data_shape = %s"
        params.append(data_shape)

    query += " ORDER BY symbol"

    return _execute_to_dataframe(conn, query, params, index_col="id", index_name="id")
