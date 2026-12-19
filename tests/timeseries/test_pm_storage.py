"""Tests for prediction market storage operations."""

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import call

import psycopg
import pytest

from lseg_toolkit.timeseries.prediction_markets.models import (
    Candlestick,
    Market,
    Series,
)
from lseg_toolkit.timeseries.prediction_markets.schema import (
    PM_COMPRESSION_SQL,
    PM_HYPERTABLE_SQL,
    PM_SCHEMA_SQL,
    init_pm_schema,
    seed_kalshi_platform,
    seed_polymarket_platform,
)
from lseg_toolkit.timeseries.prediction_markets.storage import (
    get_markets_by_event,
    get_markets_by_series,
    get_platform_by_name,
    upsert_candlestick,
    upsert_candlesticks,
    upsert_market,
    upsert_markets,
    upsert_series,
)

from .conftest import make_market, make_mock_conn


class TestUpsertSeries:
    """Tests for series upsert."""

    def test_upsert_returns_id(self):
        conn, cursor = make_mock_conn(fetchone={"id": 5})

        series = Series(
            platform_id=1,
            series_ticker="KXFED",
            title="Fed Funds Rate Target",
        )
        result = upsert_series(conn, series)

        assert result == 5
        sql = cursor.execute.call_args[0][0]
        assert "ON CONFLICT" in sql
        assert "platform_id, series_ticker" in sql


class TestUpsertMarket:
    """Tests for market upsert."""

    def test_upsert_returns_id(self):
        conn, _ = make_mock_conn(fetchone={"id": 42})

        market = Market(
            platform_id=1,
            market_ticker="KXFED-26JAN-T4.50",
            platform_market_id="abc-123",
            title="Fed rate above 4.50%",
            strike_value=4.50,
            status="settled",
        )
        result = upsert_market(conn, market)

        assert result == 42

    def test_upsert_includes_meeting_and_last_trade_time(self):
        conn, cursor = make_mock_conn(fetchone={"id": 1})
        ts = datetime(2026, 3, 15, 19, 12, 7, tzinfo=UTC)
        upsert_market(conn, make_market(fomc_meeting_id=10, last_trade_time=ts))
        params = cursor.execute.call_args.args[1]
        assert params["fomc_meeting_id"] == 10
        assert params["last_trade_time"] == ts


class TestUpsertCandlestick:
    """Tests for candlestick upsert."""

    def test_upsert_single(self, mock_db):
        conn, cursor = mock_db
        ts = datetime(2025, 1, 28, 0, 0, 0, tzinfo=UTC)

        candle = Candlestick(
            market_id=1,
            ts=ts,
            price_open=0.95,
            price_close=0.97,
            volume=150,
        )
        upsert_candlestick(conn, candle)

        sql = cursor.execute.call_args[0][0]
        assert "ON CONFLICT" in sql
        assert "market_id" in sql

    def test_upsert_batch(self, mock_db):
        """upsert_candlesticks should handle multiple candles."""
        conn, cursor = mock_db

        candles = [
            Candlestick(
                market_id=1,
                ts=datetime(2025, 1, d, tzinfo=UTC),
                price_close=0.95 + d * 0.01,
            )
            for d in range(1, 4)
        ]
        count = upsert_candlesticks(conn, candles)

        assert count == 3
        cursor.execute.assert_not_called()
        cursor.executemany.assert_called_once()
        sql, rows = cursor.executemany.call_args.args
        assert "ON CONFLICT" in sql
        assert list(rows) == [candle.model_dump() for candle in candles]


class TestQueryOperations:
    """Tests for query functions."""

    def test_get_platform_by_name(self, mock_db):
        conn, cursor = mock_db
        cursor.fetchone.return_value = {
            "id": 1,
            "name": "kalshi",
            "display_name": "Kalshi",
        }

        result = get_platform_by_name(conn, "kalshi")

        assert result["name"] == "kalshi"

    def test_get_markets_by_series(self, mock_db):
        conn, cursor = mock_db
        cursor.fetchall.return_value = [
            {"id": 1, "market_ticker": "KXFED-26JAN-T4.50"},
            {"id": 2, "market_ticker": "KXFED-26JAN-T4.25"},
        ]

        result = get_markets_by_series(conn, series_id=1)

        assert len(result) == 2

    def test_get_markets_by_series_with_status(self, mock_db):
        conn, cursor = mock_db

        get_markets_by_series(conn, series_id=1, status="settled")

        params = cursor.execute.call_args[0][1]
        assert params["status"] == "settled"

    def test_get_markets_by_event(self, mock_db):
        conn, cursor = mock_db
        cursor.fetchall.return_value = [
            {"id": 1, "market_ticker": "KXFED-26JAN-T4.50"},
        ]

        result = get_markets_by_event(conn, event_ticker="KXFED-26JAN")

        assert len(result) == 1
        params = cursor.execute.call_args[0][1]
        assert params["event_ticker"] == "KXFED-26JAN"


def test_empty_candlestick_batch_does_not_open_cursor(mock_db):
    conn, _ = mock_db
    assert upsert_candlesticks(conn, []) == 0
    conn.cursor.assert_not_called()


def test_large_candlestick_batch_uses_one_cursor_and_dispatch(mock_db):
    conn, cursor = mock_db
    candles = [
        Candlestick(market_id=i, ts=datetime(2026, 1, 1, tzinfo=UTC))
        for i in range(200)
    ]
    assert upsert_candlesticks(conn, candles) == 200
    conn.cursor.assert_called_once()
    cursor.execute.assert_not_called()
    cursor.executemany.assert_called_once()
    assert len(list(cursor.executemany.call_args.args[1])) == 200


def test_metadata_upsert_preserves_enrichment_and_monotonic_trade_time(mock_db):
    conn, cursor = mock_db
    market = make_market(settlement_value=0)
    upsert_market(conn, market)
    sql, params = cursor.execute.call_args.args
    sql = " ".join(sql.split())
    assert params["settlement_value"] == 0
    for field in (
        "settlement_value",
        "result",
        "fomc_meeting_id",
        "volume",
        "open_time",
        "token_id",
        "close_time",
        "open_interest",
    ):
        assert f"{field} = COALESCE(EXCLUDED.{field}, pm_markets.{field})" in sql
    assert (
        "last_trade_time = GREATEST(EXCLUDED.last_trade_time, "
        "pm_markets.last_trade_time)" in sql
    )


def test_single_and_batch_serialize_identical_python_parameters(mock_db):
    conn, cursor = mock_db
    candle = Candlestick(market_id=7, ts=datetime(2026, 1, 1, tzinfo=UTC), volume=0)
    upsert_candlestick(conn, candle)
    upsert_candlesticks(conn, [candle])
    single = cursor.execute.call_args.args[1]
    assert list(cursor.executemany.call_args.args[1]) == [single]
    assert single["ts"] == candle.ts


def test_older_partial_update_cannot_reopen_market_or_replace_newer_price(mock_db):
    conn, cursor = mock_db
    newer = datetime(2026, 3, 20, tzinfo=UTC)
    older = datetime(2026, 3, 18, tzinfo=UTC)

    # Exercise the actual upsert using SQLite equivalents of PostgreSQL functions.
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("NOW", 0, lambda: "now")
        db.create_function(
            "GREATEST", 2, lambda a, b: max(filter(None, (a, b)), default=None)
        )
        fields = ", ".join(name for name in Market.model_fields if name != "id")
        db.execute(
            f"CREATE TABLE pm_markets (id INTEGER PRIMARY KEY, {fields}, "
            "UNIQUE(platform_id, market_ticker))"
        )

        def save(**updates):
            upsert_market(conn, make_market(**updates))
            statement, params = cursor.execute.call_args.args
            assert params["status"] == updates.get("status")
            if params["last_trade_time"]:
                params["last_trade_time"] = params["last_trade_time"].isoformat()
            db.execute(re.sub(r"%\((\w+)\)s", r":\1", statement), params).fetchone()
            return db.execute(
                "SELECT status, last_price, last_trade_time FROM pm_markets"
            ).fetchone()

        assert save() == ("active", None, None)
        for status in ("closed", "settled"):
            expected = (status, 0.95, newer.isoformat())
            assert (
                save(status=status, last_price=0.95, last_trade_time=newer) == expected
            )
            assert save(last_price=0.20, last_trade_time=older) == expected
            assert (
                save(status="active", last_price=0.20, last_trade_time=older)
                == expected
            )
            assert save(last_price=0.20) == expected
        assert save(last_price=0, last_trade_time=newer) == (
            "settled",
            0,
            newer.isoformat(),
        )
        latest = datetime(2026, 3, 21, tzinfo=UTC)
        assert save(last_trade_time=latest) == ("settled", None, latest.isoformat())
        assert save(status="active", last_price=0.7, last_trade_time=latest) == (
            "active",
            0.7,
            latest.isoformat(),
        )


def test_market_batch_uses_one_cursor_and_the_single_row_conflict_rules():
    conn, cursor = make_mock_conn()
    assert upsert_markets(conn, []) == {}
    conn.cursor.assert_not_called()
    markets = [
        Market(
            platform_id=2,
            market_ticker=f"M{i}",
            platform_market_id=str(i),
            title="test",
            last_trade_time=datetime(2026, 1, 1, tzinfo=UTC),
        )
        for i in range(50)
    ]
    markets[0].status = "settled"
    markets[0].settlement_value = 0
    expected = {m.market_ticker: 500 - 3 * i for i, m in enumerate(markets)}
    cursor.fetchone.side_effect = [{"id": mid} for mid in expected.values()]
    cursor.nextset.side_effect = [True] * 49
    assert upsert_markets(conn, markets) == expected
    conn.cursor.assert_called_once()
    conn.commit.assert_not_called()
    cursor.execute.assert_not_called()
    cursor.executemany.assert_called_once()
    assert cursor.executemany.call_args.kwargs == {"returning": True}
    assert cursor.nextset.call_count == 49
    sql, rows = cursor.executemany.call_args.args
    params = list(rows)
    assert [row["market_ticker"] for row in params] == list(expected)
    assert params[0]["status"] == "settled"
    assert params[1]["status"] is None
    single, single_cursor = make_mock_conn()
    for i in (0, 1):
        upsert_market(single, markets[i])
        single_cursor.execute.assert_called_with(sql, params[i])


def test_pm_schema_contract():
    for fragment in [
        "CREATE TABLE IF NOT EXISTS pm_platforms",
        "CREATE TABLE IF NOT EXISTS pm_series",
        "CREATE TABLE IF NOT EXISTS pm_markets",
        "CREATE TABLE IF NOT EXISTS pm_candlesticks",
        "REFERENCES fomc_meetings(id)",
        "REFERENCES pm_markets(id)",
        "idx_pm_markets_event_ticker",
        "idx_pm_markets_status",
        "last_trade_time TIMESTAMPTZ",
        "ADD COLUMN IF NOT EXISTS last_trade_time",
        "ADD COLUMN IF NOT EXISTS settlement_value",
        "condition_id TEXT",
        "token_id TEXT",
        "outcome_label TEXT",
        "idx_pm_markets_condition_id",
        "idx_pm_markets_token_id",
    ]:
        assert fragment in PM_SCHEMA_SQL
    assert "pm_candlesticks" in PM_HYPERTABLE_SQL
    assert "compress_segmentby" in PM_COMPRESSION_SQL
    assert "market_id" in PM_COMPRESSION_SQL


def test_init_executes_sql(mock_db):
    conn, cursor = mock_db
    init_pm_schema(conn)
    cursor.execute.assert_has_calls(
        [call(PM_SCHEMA_SQL), call(PM_HYPERTABLE_SQL), call(PM_COMPRESSION_SQL)]
    )
    conn.commit.assert_called_once()


@pytest.mark.parametrize(
    "seed, platform_id, name, url, regulated",
    [
        (
            seed_kalshi_platform,
            1,
            "Kalshi",
            "https://api.elections.kalshi.com/trade-api/v2",
            True,
        ),
        (
            seed_polymarket_platform,
            2,
            "Polymarket",
            "https://gamma-api.polymarket.com",
            False,
        ),
    ],
)
def test_seed_platform(seed, platform_id, name, url, regulated):
    conn, cursor = make_mock_conn(fetchone={"id": platform_id})
    assert seed(conn) == platform_id
    cursor.execute.assert_called_once()
    sql, params = cursor.execute.call_args.args
    assert params == (name.lower(), name, url, regulated)
    assert "ON CONFLICT" in sql


@pytest.mark.parametrize("already", [True, False])
def test_compression_error_exits_savepoint_before_handling(already):
    conn, cursor = make_mock_conn()
    error = psycopg.Error("already enabled" if already else "permission denied")
    cursor.execute.side_effect = [
        None,
        None,
        error,
    ]
    if already:
        init_pm_schema(conn)
        conn.commit.assert_called_once()
    else:
        with pytest.raises(psycopg.Error, match="permission"):
            init_pm_schema(conn)
        conn.commit.assert_not_called()
    conn.transaction.assert_called_once()
    assert conn.transaction.return_value.__exit__.call_args.args[1] is error
