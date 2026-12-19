"""
Instrument CRUD operations for PostgreSQL/TimescaleDB storage.

This module provides functions for saving, updating, and retrieving
instrument metadata, including type-specific details tables.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any

import psycopg

from lseg_toolkit.exceptions import StorageError
from lseg_toolkit.timeseries.enums import AssetClass, DataShape
from lseg_toolkit.timeseries.models.instruments import futures_root

from .queries import Queries
from .types import (
    BondDetails,
    EquityDetails,
    ETFDetails,
    FixingDetails,
    FuturesDetails,
    FXDetails,
    IndexDetails,
    RateDetails,
)

# =============================================================================
# Asset Class to Data Shape Mapping
# =============================================================================

ASSET_CLASS_TO_DATA_SHAPE: dict[AssetClass, DataShape] = {
    AssetClass.BOND_FUTURES: DataShape.OHLCV,
    AssetClass.STIR_FUTURES: DataShape.OHLCV,
    AssetClass.INDEX_FUTURES: DataShape.OHLCV,
    AssetClass.FX_FUTURES: DataShape.OHLCV,
    AssetClass.COMMODITY_FUTURES: DataShape.OHLCV,  # CLc1, GCc1, NGc1
    AssetClass.EQUITY: DataShape.OHLCV,
    AssetClass.ETF: DataShape.OHLCV,  # SPY.P, QQQ.O
    AssetClass.EQUITY_INDEX: DataShape.OHLCV,  # .SPX, .DJI, .VIX
    AssetClass.FX_SPOT: DataShape.QUOTE,
    AssetClass.FX_FORWARD: DataShape.QUOTE,
    AssetClass.COMMODITY: DataShape.QUOTE,  # XAU=, XAG= (spot commodities are bid/ask)
    # Rate (IR derivatives)
    AssetClass.OIS: DataShape.RATE,
    AssetClass.IRS: DataShape.RATE,
    AssetClass.FRA: DataShape.RATE,
    AssetClass.DEPOSIT: DataShape.RATE,
    AssetClass.REPO: DataShape.RATE,
    AssetClass.CDS: DataShape.RATE,
    # Bond (govt/corp yields)
    AssetClass.GOVT_YIELD: DataShape.BOND,
    AssetClass.CORP_BOND: DataShape.BOND,
    # Fixing (daily benchmark rates)
    AssetClass.FIXING: DataShape.FIXING,
    # Options (use OHLCV for historical bars)
    AssetClass.OPTION: DataShape.OHLCV,
}


def get_data_shape(asset_class: AssetClass) -> DataShape:
    """Get the data shape for an asset class."""
    return ASSET_CLASS_TO_DATA_SHAPE.get(asset_class, DataShape.OHLCV)


# =============================================================================
# Detail Table Configuration
# =============================================================================

# TypedDict declarations are the field allowlists for each shared detail family.
_FUTURES = ("instrument_futures", tuple(FuturesDetails.__annotations__))
_FX = ("instrument_fx", tuple(FXDetails.__annotations__))
_RATE = ("instrument_rate", tuple(RateDetails.__annotations__))
_CDS = (
    "instrument_cds",
    (
        "index_family",
        "series",
        "tenor",
        "currency",
        "restructuring_type",
        "reference_entity",
    ),
)
_BOND = ("instrument_bond", tuple(BondDetails.__annotations__))
_FIXING = ("instrument_fixing", tuple(FixingDetails.__annotations__))
_EQUITY = ("instrument_equity", tuple(EquityDetails.__annotations__))
_ETF = ("instrument_etf", tuple(ETFDetails.__annotations__))
_INDEX = ("instrument_index", tuple(IndexDetails.__annotations__))
_COMMODITY = (
    "instrument_commodity",
    ("commodity_type", "unit", "currency", "quote_convention"),
)
_OPTION = (
    "instrument_option",
    (
        "underlying_symbol",
        "underlying_id",
        "option_type",
        "strike",
        "expiry_date",
        "exercise_style",
        "contract_size",
        "exchange",
        "root_symbol",
    ),
)

DETAIL_TABLES = MappingProxyType(
    {
        "bond_futures": _FUTURES,
        "stir_futures": _FUTURES,
        "index_futures": _FUTURES,
        "fx_futures": _FUTURES,
        "commodity_futures": _FUTURES,
        "fx_spot": _FX,
        "fx_forward": _FX,
        "ois": _RATE,
        "irs": _RATE,
        "fra": _RATE,
        "deposit": _RATE,
        "repo": _RATE,
        "cds": _CDS,
        "govt_yield": _BOND,
        "corp_bond": _BOND,
        "fixing": _FIXING,
        "equity": _EQUITY,
        "etf": _ETF,
        "equity_index": _INDEX,
        "commodity": _COMMODITY,
        "option": _OPTION,
    }
)


# Default values for required fields by asset class
REQUIRED_FIELD_DEFAULTS: dict[str, dict[str, str | int]] = {
    "ois": {"rate_type": "OIS"},
    "irs": {"rate_type": "IRS"},
    "fra": {"rate_type": "FRA"},
    "deposit": {"rate_type": "DEPOSIT"},
    "repo": {"rate_type": "REPO"},
    "cds": {"rate_type": "CDS"},
    "govt_yield": {"issuer_type": "GOVT"},
    "corp_bond": {"issuer_type": "CORP"},
}


def _upsert_instrument_details(
    conn: psycopg.Connection[dict[str, Any]],
    instrument_id: int,
    asset_class: str,
    *,
    default_underlying: str,
    **kwargs,
) -> None:
    """
    Upsert instrument details to the appropriate table.

    This replaces 7+ individual _save_*_details functions with a single
    unified function that routes to the correct table based on asset_class.

    Args:
        conn: Database connection.
        instrument_id: Instrument ID.
        asset_class: Asset class value (e.g., 'bond_futures', 'fx_spot').
        **kwargs: Detail fields for the asset class.
    """
    if asset_class not in DETAIL_TABLES:
        return  # No detail table for this asset class

    table, valid_fields = DETAIL_TABLES[asset_class]

    # Add defaults for required fields if not provided
    if asset_class in REQUIRED_FIELD_DEFAULTS:
        for field, default in REQUIRED_FIELD_DEFAULTS[asset_class].items():
            if field not in kwargs or kwargs[field] is None:
                kwargs[field] = default

    # Filter to only valid fields that have values
    details = {k: v for k, v in kwargs.items() if k in valid_fields and v is not None}

    if not details:
        return

    # The master upsert holds the instrument lock. Partial updates to other
    # families may omit fields that PostgreSQL requires on insert.
    with conn.cursor() as cur:
        updates = tuple(details)
        if table == "instrument_futures":
            # Supply a required root on insert without overwriting an existing
            # explicit root when only continuous_type was requested.
            if not details.get("underlying"):
                details["underlying"] = default_underlying
        else:
            cur.execute(
                f"SELECT 1 FROM {table} WHERE instrument_id = %s", [instrument_id]
            )
            if cur.fetchone():
                assignments = ", ".join(f"{k} = %s" for k in updates)
                cur.execute(
                    f"UPDATE {table} SET {assignments} WHERE instrument_id = %s",
                    [*details.values(), instrument_id],
                )
                return

        cols = ["instrument_id", *details]
        placeholders = ", ".join("%s" for _ in cols)
        assignments = ", ".join(f"{k} = EXCLUDED.{k}" for k in updates)
        cur.execute(
            f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT (instrument_id) DO UPDATE SET {assignments}",
            [instrument_id, *details.values()],
        )


# =============================================================================
# Instrument CRUD
# =============================================================================


def save_instrument(
    conn: psycopg.Connection[dict[str, Any]],
    symbol: str,
    name: str,
    asset_class: AssetClass,
    lseg_ric: str,
    data_shape: DataShape | None = None,
    **kwargs,
) -> int:
    """
    Save or update an instrument.

    Args:
        conn: Database connection.
        symbol: Instrument symbol.
        name: Human-readable name.
        asset_class: Asset class.
        lseg_ric: LSEG RIC code.
        data_shape: Data shape (auto-inferred from asset_class if not provided).
        **kwargs: Additional fields for specific instrument types.

    Returns:
        Instrument ID.

    Raises:
        StorageError: If save fails.
    """
    # Auto-infer data_shape from asset_class if not provided
    if data_shape is None:
        data_shape = get_data_shape(asset_class)

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO instruments
                    (symbol, name, asset_class, data_shape, lseg_ric, updated_at)
                VALUES (%s, %s, %s, %s, %s, current_timestamp)
                ON CONFLICT (symbol) DO UPDATE SET
                    name = EXCLUDED.name,
                    updated_at = EXCLUDED.updated_at
                WHERE instruments.asset_class = EXCLUDED.asset_class
                  AND instruments.data_shape = EXCLUDED.data_shape
                  AND instruments.lseg_ric = EXCLUDED.lseg_ric
                RETURNING id
                """,
                [symbol, name, asset_class.value, data_shape.value, lseg_ric],
            )
            result = cur.fetchone()
            if result is None:
                raise StorageError(
                    f"Conflicting instrument identity for {symbol}: expected "
                    f"{asset_class.value}, {data_shape.value}, {lseg_ric}"
                )
            instrument_id = result["id"]

        # Save type-specific details using unified function
        if kwargs:
            _upsert_instrument_details(
                conn,
                instrument_id,
                asset_class.value,
                default_underlying=futures_root(lseg_ric or symbol),
                **kwargs,
            )

        return instrument_id
    except psycopg.Error as e:
        raise StorageError(f"Failed to save instrument {symbol}: {e}") from e


def get_instrument(
    conn: psycopg.Connection[dict[str, Any]],
    symbol: str,
    *,
    for_share: bool = False,
) -> dict | None:
    """
    Get instrument by symbol.

    Args:
        conn: Database connection.
        symbol: Instrument symbol.
        for_share: Lock the matched instrument row with ``FOR SHARE``.

    Returns:
        Instrument dict or None if not found.
    """
    sql = "SELECT * FROM instruments WHERE symbol = %s"
    if for_share:
        sql += " FOR SHARE"
    with conn.cursor() as cur:
        cur.execute(sql, [symbol])
        result = cur.fetchone()
        return dict(result) if result else None


def get_instrument_id(
    conn: psycopg.Connection[dict[str, Any]], symbol: str
) -> int | None:
    """
    Get instrument ID by symbol.

    Args:
        conn: Database connection.
        symbol: Instrument symbol.

    Returns:
        Instrument ID or None if not found.
    """
    with conn.cursor() as cur:
        cur.execute(*Queries.instrument_exists(symbol))
        result = cur.fetchone()
    return result["id"] if result else None


def get_instrument_by_ric(
    conn: psycopg.Connection[dict[str, Any]], lseg_ric: str
) -> dict | None:
    """
    Get instrument by LSEG RIC.

    Args:
        conn: Database connection.
        lseg_ric: LSEG RIC code.

    Returns:
        Instrument dict or None if not found.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM instruments WHERE lseg_ric = %s", [lseg_ric])
        result = cur.fetchone()
        return dict(result) if result else None


def get_instruments(
    conn: psycopg.Connection[dict[str, Any]], asset_class: AssetClass | None = None
) -> list[dict]:
    """
    Get all instruments, optionally filtered by asset class.

    Args:
        conn: Database connection.
        asset_class: Optional asset class filter.

    Returns:
        List of instrument dicts.
    """
    with conn.cursor() as cur:
        if asset_class:
            cur.execute(
                "SELECT * FROM instruments WHERE asset_class = %s ORDER BY symbol",
                [asset_class.value],
            )
        else:
            cur.execute("SELECT * FROM instruments ORDER BY symbol")

        # With dict_row, fetchall() returns list of dicts directly
        return [dict(row) for row in cur.fetchall()]
