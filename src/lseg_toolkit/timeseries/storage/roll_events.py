"""
Roll event tracking for continuous futures contracts.

This module provides functions for recording and retrieving roll events
when continuous futures contracts switch from one underlying contract to another.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from typing import Any

import psycopg

from lseg_toolkit.exceptions import StorageError
from lseg_toolkit.timeseries.models import RollEvent

from .instruments import get_instrument_id

# Existing deployments can contain duplicate rows. Lock the parent once per
# transaction and reuse the oldest matching ID, without requiring a migration.
_SAVE_EVENT = """
WITH existing AS (
    UPDATE roll_events
    SET from_price = %(from_price)s, to_price = %(to_price)s,
        price_gap = %(price_gap)s, adjustment_factor = %(adjustment_factor)s
    WHERE continuous_id = %(continuous_id)s AND roll_date = %(roll_date)s
        AND from_contract = %(from_contract)s AND to_contract = %(to_contract)s
        AND roll_method = %(roll_method)s
    RETURNING id
), inserted AS (
    INSERT INTO roll_events (
        continuous_id, roll_date, from_contract, to_contract,
        from_price, to_price, price_gap, adjustment_factor, roll_method
    )
    SELECT %(continuous_id)s, %(roll_date)s, %(from_contract)s, %(to_contract)s,
           %(from_price)s, %(to_price)s, %(price_gap)s, %(adjustment_factor)s,
           %(roll_method)s
    WHERE NOT EXISTS (SELECT 1 FROM existing)
    RETURNING id
)
SELECT id FROM inserted UNION ALL SELECT id FROM existing ORDER BY id LIMIT 1
"""


def _lock_instrument(cur: psycopg.Cursor[dict[str, Any]], symbol: str) -> int:
    cur.execute(
        "SELECT id FROM instruments WHERE symbol = %s FOR NO KEY UPDATE", [symbol]
    )
    row = cur.fetchone()
    if row is None:
        raise StorageError(f"Instrument not found: {symbol}")
    return row["id"]


def _event_params(instrument_id: int, event: RollEvent) -> dict[str, Any]:
    return {
        **event.to_dict(),
        "roll_date": event.roll_date,
        "continuous_id": instrument_id,
    }


def save_roll_events(
    conn: psycopg.Connection[dict[str, Any]],
    continuous_symbol: str,
    events: Iterable[RollEvent],
) -> int:
    """Save a batch and return the number of distinct events processed."""
    unique = {
        (e.roll_date, e.from_contract, e.to_contract, e.roll_method): e for e in events
    }
    if not unique:
        return 0
    try:
        with conn.cursor() as cur:
            ident = _lock_instrument(cur, continuous_symbol)
            cur.executemany(
                _SAVE_EVENT, (_event_params(ident, e) for e in unique.values())
            )
        return len(unique)
    except psycopg.Error as e:
        raise StorageError(f"Failed to save roll events: {e}") from e


def save_roll_event(
    conn: psycopg.Connection[dict[str, Any]],
    continuous_symbol: str,
    roll_date: date,
    from_contract: str,
    to_contract: str,
    from_price: float,
    to_price: float,
    roll_method: str,
) -> int:
    """
    Save a roll event for a continuous contract.

    Args:
        conn: Database connection.
        continuous_symbol: Symbol of continuous contract.
        roll_date: Date of the roll.
        from_contract: Contract being rolled out of.
        to_contract: Contract being rolled into.
        from_price: Price of from_contract at roll.
        to_price: Price of to_contract at roll.
        roll_method: Method used to determine roll.

    Returns:
        Roll event ID.

    Raises:
        StorageError: If save fails.
    """
    event = RollEvent(
        roll_date, from_contract, to_contract, from_price, to_price, roll_method
    )
    try:
        with conn.cursor() as cur:
            instrument_id = _lock_instrument(cur, continuous_symbol)
            cur.execute(_SAVE_EVENT, _event_params(instrument_id, event))
            result = cur.fetchone()
            if result is None:
                raise RuntimeError("INSERT RETURNING id produced no row")
            return result["id"]
    except psycopg.Error as e:
        raise StorageError(f"Failed to save roll event: {e}") from e


def get_roll_events(
    conn: psycopg.Connection[dict[str, Any]], continuous_symbol: str
) -> list[dict]:
    """
    Get roll events for a continuous contract.

    Args:
        conn: Database connection.
        continuous_symbol: Symbol of continuous contract.

    Returns:
        List of roll event dicts.
    """
    instrument_id = get_instrument_id(conn, continuous_symbol)
    if instrument_id is None:
        return []

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT roll_date, from_contract, to_contract,
                   from_price, to_price, price_gap, adjustment_factor, roll_method
            FROM roll_events
            WHERE continuous_id = %s
            ORDER BY roll_date ASC
            """,
            [instrument_id],
        )
        # With dict_row, fetchall() returns list of dicts directly
        return [dict(row) for row in cur.fetchall()]
