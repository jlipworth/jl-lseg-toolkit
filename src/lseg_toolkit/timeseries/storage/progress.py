"""
Extraction progress tracking for batch data operations.

This module provides functions for tracking the progress of data extractions,
including extraction logs and batch progress records.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import psycopg

from lseg_toolkit.timeseries.enums import Granularity

from .instruments import get_instrument_id


def log_extraction(
    conn: psycopg.Connection[dict[str, Any]],
    symbol: str,
    start_date: date,
    end_date: date,
    granularity: Granularity,
    rows_fetched: int,
) -> None:
    """
    Log an extraction event.

    Args:
        conn: Database connection.
        symbol: Instrument symbol.
        start_date: Extraction start date.
        end_date: Extraction end date.
        granularity: Data granularity.
        rows_fetched: Number of rows fetched.
    """
    instrument_id = get_instrument_id(conn, symbol)
    if instrument_id is None:
        return

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO extraction_log (
                instrument_id, start_date, end_date, granularity, rows_fetched
            )
            VALUES (%s, %s, %s, %s, %s)
            """,
            [instrument_id, start_date, end_date, granularity.value, rows_fetched],
        )


def get_extraction_progress(
    conn: psycopg.Connection[dict[str, Any]],
    asset_class: str | None = None,
    instrument: str | None = None,
    status: str | None = None,
) -> list[dict]:
    """
    Get extraction progress records.

    Args:
        conn: Database connection.
        asset_class: Filter by asset class.
        instrument: Filter by instrument.
        status: Filter by status.

    Returns:
        List of progress record dicts.
    """
    query = "SELECT * FROM extraction_progress WHERE 1=1"
    params = []

    if asset_class:
        query += " AND asset_class = %s"
        params.append(asset_class)
    if instrument:
        query += " AND instrument = %s"
        params.append(instrument)
    if status:
        query += " AND status = %s"
        params.append(status)

    query += " ORDER BY id"

    with conn.cursor() as cur:
        cur.execute(query, params)
        return list(cur.fetchall())
