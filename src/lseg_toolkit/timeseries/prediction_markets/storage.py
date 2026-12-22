"""Storage operations for prediction market data."""

from collections.abc import Sequence
from datetime import datetime
from itertools import batched
from typing import Any

import psycopg
from psycopg.rows import dict_row

from lseg_toolkit.timeseries.prediction_markets.models import (
    Candlestick,
    Market,
    Series,
)


def upsert_series(conn: psycopg.Connection[dict[str, Any]], series: Series) -> int:
    """
    Insert or update a prediction market series.

    Returns:
        The series ID.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO pm_series (platform_id, series_ticker, title, category)
            VALUES (%(platform_id)s, %(series_ticker)s, %(title)s, %(category)s)
            ON CONFLICT (platform_id, series_ticker) DO UPDATE SET
                title = EXCLUDED.title,
                category = EXCLUDED.category
            RETURNING id
            """,
            {
                "platform_id": series.platform_id,
                "series_ticker": series.series_ticker,
                "title": series.title,
                "category": series.category,
            },
        )
        result = cur.fetchone()
        return result["id"] if result else 0


MARKET_BATCH_SIZE = 1000
MARKET_UPSERT_SQL = """
INSERT INTO pm_markets (
    platform_id, series_id, market_ticker, platform_market_id,
    event_ticker, condition_id, token_id, outcome_label, event_slug, question_slug,
    title, subtitle, strike_value,
    open_time, close_time, status, result, settlement_value,
    last_price, last_trade_time, volume, open_interest, fomc_meeting_id,
    updated_at
) VALUES (
    %(platform_id)s, %(series_id)s, %(market_ticker)s, %(platform_market_id)s,
    %(event_ticker)s, %(condition_id)s, %(token_id)s,
    %(outcome_label)s, %(event_slug)s, %(question_slug)s,
    %(title)s, %(subtitle)s, %(strike_value)s,
    %(open_time)s, %(close_time)s, COALESCE(%(status)s, 'active'),
    %(result)s, %(settlement_value)s,
    %(last_price)s, %(last_trade_time)s, %(volume)s, %(open_interest)s,
    %(fomc_meeting_id)s,
    NOW()
)
ON CONFLICT (platform_id, market_ticker) DO UPDATE SET
    series_id = COALESCE(EXCLUDED.series_id, pm_markets.series_id),
    event_ticker = COALESCE(EXCLUDED.event_ticker, pm_markets.event_ticker),
    condition_id = COALESCE(EXCLUDED.condition_id, pm_markets.condition_id),
    token_id = COALESCE(EXCLUDED.token_id, pm_markets.token_id),
    outcome_label = COALESCE(EXCLUDED.outcome_label, pm_markets.outcome_label),
    event_slug = COALESCE(EXCLUDED.event_slug, pm_markets.event_slug),
    question_slug = COALESCE(EXCLUDED.question_slug, pm_markets.question_slug),
    title = COALESCE(EXCLUDED.title, pm_markets.title),
    subtitle = COALESCE(EXCLUDED.subtitle, pm_markets.subtitle),
    strike_value = COALESCE(EXCLUDED.strike_value, pm_markets.strike_value),
    open_time = COALESCE(EXCLUDED.open_time, pm_markets.open_time),
    close_time = COALESCE(EXCLUDED.close_time, pm_markets.close_time),
    status = CASE
        WHEN EXCLUDED.status = 'active' AND
            pm_markets.status IN ('closed', 'settled')
            AND EXCLUDED.last_trade_time < pm_markets.last_trade_time
            THEN pm_markets.status
        ELSE COALESCE(%(status)s, pm_markets.status)
    END,
    result = COALESCE(EXCLUDED.result, pm_markets.result),
    settlement_value = COALESCE(EXCLUDED.settlement_value,
                                pm_markets.settlement_value),
    last_price = CASE
        WHEN EXCLUDED.last_trade_time IS NOT NULL AND
            (pm_markets.last_trade_time IS NULL OR
             EXCLUDED.last_trade_time > pm_markets.last_trade_time)
            THEN EXCLUDED.last_price
        WHEN EXCLUDED.last_trade_time IS NOT DISTINCT FROM
             pm_markets.last_trade_time
            THEN COALESCE(EXCLUDED.last_price, pm_markets.last_price)
        ELSE pm_markets.last_price
    END,
    last_trade_time = GREATEST(EXCLUDED.last_trade_time, pm_markets.last_trade_time),
    volume = COALESCE(EXCLUDED.volume, pm_markets.volume),
    open_interest = COALESCE(EXCLUDED.open_interest, pm_markets.open_interest),
    fomc_meeting_id = COALESCE(EXCLUDED.fomc_meeting_id, pm_markets.fomc_meeting_id),
    updated_at = NOW()
RETURNING id
"""


def _market_params(market: Market) -> dict[str, Any]:
    params = market.model_dump()
    if "status" not in market.model_fields_set:
        params["status"] = None
    return params


def upsert_market(conn: psycopg.Connection[dict[str, Any]], market: Market) -> int:
    """Insert or update a prediction market contract and return its ID."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(MARKET_UPSERT_SQL, _market_params(market))
        result = cur.fetchone()
        return result["id"] if result else 0


def upsert_markets(
    conn: psycopg.Connection[dict[str, Any]], markets: Sequence[Market]
) -> dict[str, int]:
    """Upsert one platform's contracts in input order and return IDs by ticker."""
    if not markets:
        return {}
    ids: dict[str, int] = {}
    with conn.cursor(row_factory=dict_row) as cur:
        # Bound the RETURNING results retained by psycopg for large backfills.
        for batch in batched(markets, MARKET_BATCH_SIZE):
            cur.executemany(
                MARKET_UPSERT_SQL, map(_market_params, batch), returning=True
            )
            # Each execution produces a separate result set, in input order.
            for i, market in enumerate(batch):
                if i and not cur.nextset():
                    raise RuntimeError("Missing market upsert result set")
                row = cur.fetchone()
                if row is None:
                    raise RuntimeError(f"Missing ID for {market.market_ticker}")
                ids[market.market_ticker] = row["id"]
    return ids


CANDLESTICK_UPSERT_SQL = """
            INSERT INTO pm_candlesticks (
                market_id, ts, price_open, price_high, price_low,
                price_close, price_mean, yes_bid_close, yes_ask_close,
                volume, open_interest
            ) VALUES (
                %(market_id)s, %(ts)s, %(price_open)s, %(price_high)s, %(price_low)s,
                %(price_close)s, %(price_mean)s, %(yes_bid_close)s, %(yes_ask_close)s,
                %(volume)s, %(open_interest)s
            )
            ON CONFLICT (market_id, ts) DO UPDATE SET
                price_open = EXCLUDED.price_open,
                price_high = EXCLUDED.price_high,
                price_low = EXCLUDED.price_low,
                price_close = EXCLUDED.price_close,
                price_mean = EXCLUDED.price_mean,
                yes_bid_close = EXCLUDED.yes_bid_close,
                yes_ask_close = EXCLUDED.yes_ask_close,
                volume = EXCLUDED.volume,
                open_interest = EXCLUDED.open_interest
            """


def upsert_candlestick(
    conn: psycopg.Connection[dict[str, Any]], candle: Candlestick
) -> None:
    """Insert or update a single candlestick record."""
    with conn.cursor() as cur:
        cur.execute(
            CANDLESTICK_UPSERT_SQL,
            candle.model_dump(mode="python"),
        )


def upsert_candlesticks(
    conn: psycopg.Connection[dict[str, Any]],
    candles: list[Candlestick],
) -> int:
    """
    Insert or update multiple candlestick records.

    Returns:
        Number of records upserted.
    """
    if not candles:
        return 0
    # executemany lets psycopg pipeline the batch instead of a cursor and
    # synchronous execute per candle. Keep Python values (not JSON strings).
    with conn.cursor() as cur:
        cur.executemany(
            CANDLESTICK_UPSERT_SQL,
            (candle.model_dump(mode="python") for candle in candles),
        )
    return len(candles)


def latest_candle_times(
    conn: psycopg.Connection[dict[str, Any]], market_ids: list[int]
) -> dict[int, datetime]:
    """Return the newest candle time of each market that has candles."""
    if not market_ids:
        return {}
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT market_id, MAX(ts) AS latest_ts FROM pm_candlesticks
            WHERE market_id = ANY(%s) GROUP BY market_id
            """,
            (market_ids,),
        )
        return {row["market_id"]: row["latest_ts"] for row in cur.fetchall()}


def get_platform_by_name(
    conn: psycopg.Connection[dict[str, Any]],
    name: str,
) -> dict | None:
    """Get a platform by name."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT * FROM pm_platforms WHERE name = %s",
            (name,),
        )
        return cur.fetchone()


def get_markets_by_series(
    conn: psycopg.Connection[dict[str, Any]],
    series_id: int,
    status: str | None = None,
) -> list[dict]:
    """
    Get markets for a series, optionally filtered by status.

    Args:
        conn: PostgreSQL connection.
        series_id: The series ID.
        status: Optional filter ('active', 'closed', 'settled').

    Returns:
        List of market records as dicts.
    """
    params: dict = {"series_id": series_id}
    status_filter = ""
    if status:
        status_filter = "AND status = %(status)s"
        params["status"] = status

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT * FROM pm_markets
            WHERE series_id = %(series_id)s {status_filter}
            ORDER BY market_ticker
            """,
            params,
        )
        return list(cur.fetchall())


def get_markets_by_event(
    conn: psycopg.Connection[dict[str, Any]],
    event_ticker: str,
) -> list[dict]:
    """
    Get all markets for a Kalshi event (e.g., KXFED-26JAN).

    Args:
        conn: PostgreSQL connection.
        event_ticker: The event ticker.

    Returns:
        List of market records ordered by strike_value.
        Convert to Market models via Market(**row) for use with
        analysis functions (rate_distribution, implied_rate).
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT * FROM pm_markets
            WHERE event_ticker = %(event_ticker)s
            ORDER BY strike_value
            """,
            {"event_ticker": event_ticker},
        )
        return list(cur.fetchall())


def get_candlesticks(
    conn: psycopg.Connection[dict[str, Any]],
    market_id: int,
) -> list[dict]:
    """
    Get all candlesticks for a market, ordered by timestamp.

    Args:
        conn: PostgreSQL connection.
        market_id: The market ID.

    Returns:
        List of candlestick records as dicts.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT * FROM pm_candlesticks
            WHERE market_id = %s
            ORDER BY ts
            """,
            (market_id,),
        )
        return list(cur.fetchall())
