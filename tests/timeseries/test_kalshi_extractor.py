"""Tests for Kalshi data extractor/orchestrator."""

from datetime import UTC, date, datetime
from unittest.mock import MagicMock, patch

import pytest

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries.prediction_markets.kalshi import extractor
from lseg_toolkit.timeseries.prediction_markets.kalshi.extractor import (
    SERIES_TICKERS,
    _fetch_candlesticks_for_markets,
    _filter_markets_missing_candlesticks,
    backfill,
    daily_refresh,
    link_fomc_meeting,
    parse_candlestick,
    parse_market,
)

from .conftest import make_mock_conn


def test_series_tickers():
    assert len(SERIES_TICKERS) == 3
    assert set(SERIES_TICKERS) == {"KXFED", "KXFEDDECISION", "KXRATECUTCOUNT"}


class TestParseMarket:
    """Tests for parsing Kalshi API market dicts to Market models."""

    def test_parse_kxfed_market(self):
        raw = {
            "ticker": "KXFED-26JAN-T4.50",
            "title": "Fed rate above 4.50%",
            "subtitle": "After Jan 2026 meeting",
            "status": "finalized",
            "result": "yes",
            "last_price_dollars": "0.9700",
            "volume_fp": "1000.00",
            "open_interest_fp": "0.00",
            "open_time": "2025-12-01T14:00:00Z",
            "close_time": "2026-01-29T18:55:00Z",
            "event_ticker": "KXFED-26JAN",
            "last_trade_time": "2026-01-28T19:12:07.189355Z",
        }
        market = parse_market(raw, platform_id=1, series_id=5)

        assert market.market_ticker == "KXFED-26JAN-T4.50"
        assert market.platform_market_id == "KXFED-26JAN-T4.50"
        assert market.platform_id == 1
        assert market.series_id == 5
        assert market.strike_value == 4.50
        assert market.status == "settled"  # finalized → settled
        assert market.last_price == 0.97
        assert market.last_trade_time == datetime(
            2026, 1, 28, 19, 12, 7, 189355, tzinfo=UTC
        )
        assert market.volume == 1000

    def test_missing_status_is_only_an_insert_default(self):
        market = parse_market({"ticker": "PARTIAL"}, platform_id=1)
        assert market.status == "active"
        assert "status" not in market.model_fields_set

    def test_parse_extracts_strike_from_ticker(self):
        """Should extract strike_value from ticker like T4.50."""
        raw = {
            "ticker": "KXFED-26JAN-T3.75",
            "title": "Test",
            "status": "open",
            "open_time": "2025-12-01T14:00:00Z",
            "close_time": "2026-01-29T18:55:00Z",
        }
        market = parse_market(raw, platform_id=1, series_id=1)
        assert market.strike_value == 3.75
        assert market.status == "active"

    def test_parse_no_strike_for_decision_market(self):
        """KXFEDDECISION markets don't have T-strike in ticker."""
        raw = {
            "ticker": "KXFEDDECISION-26JAN-H25",
            "title": "Hike 25bps",
            "status": "settled",
            "open_time": "2025-12-01T14:00:00Z",
            "close_time": "2026-01-29T18:55:00Z",
        }
        market = parse_market(raw, platform_id=1, series_id=2)
        assert market.strike_value is None


class TestParseCandlestick:
    """Tests for parsing Kalshi candlestick dicts."""

    def test_parse_candlestick(self):
        raw = {
            "end_period_ts": 1706140800,
            "price": {
                "open": 0.95,
                "high": 0.98,
                "low": 0.94,
                "close": 0.97,
                "mean": 0.96,
            },
            "yes_bid": {"close": 0.96},
            "yes_ask": {"close": 0.98},
            "volume": 150,
            "open_interest": 500,
        }
        candle = parse_candlestick(raw, market_id=42)

        assert candle.market_id == 42
        assert candle.price_close == 0.97
        assert candle.price_mean == 0.96
        assert candle.yes_bid_close == 0.96
        assert candle.yes_ask_close == 0.98
        assert candle.volume == 150

    def test_parse_candlestick_timestamp(self):
        """end_period_ts should become a UTC datetime."""
        raw = {
            "end_period_ts": 1706140800,
            "price": {},
            "volume": 0,
            "open_interest": 0,
        }
        candle = parse_candlestick(raw, market_id=1)
        assert candle.ts.tzinfo == UTC


class TestLinkFOMCMeeting:
    """Tests for FOMC meeting linkage."""

    def test_links_by_close_time_date(self):
        """Should match close_time date to fomc_meetings.meeting_date."""
        mock_conn, _ = make_mock_conn(fetchone={"id": 10})

        close_time = datetime(2026, 1, 29, 18, 55, 0, tzinfo=UTC)
        meeting_id = link_fomc_meeting(mock_conn, close_time)

        assert meeting_id == 10

    def test_returns_none_when_no_match(self, mock_db):
        """Should return None for non-FOMC dates (e.g., Dec 31)."""
        mock_conn, _ = mock_db

        close_time = datetime(2026, 12, 31, 23, 59, 0, tzinfo=UTC)
        meeting_id = link_fomc_meeting(mock_conn, close_time)

        assert meeting_id is None


class TestFetchCandlesticksForMarkets:
    """Tests for candlestick persistence orchestration."""

    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.extractor.get_connection")
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.kalshi.extractor.upsert_candlesticks"
    )
    def test_uses_fresh_write_connection_per_market(
        self, mock_upsert_candlesticks, mock_get_connection
    ):
        mock_conn = MagicMock()
        mock_write_conn = MagicMock()
        mock_client = MagicMock()
        mock_client.get_candlesticks.return_value = [
            {
                "end_period_ts": 1706140800,
                "price": {"close": 0.97},
                "volume": 150,
                "open_interest": 500,
            }
        ]
        mock_upsert_candlesticks.return_value = 1
        mock_get_connection.return_value.__enter__ = MagicMock(
            return_value=mock_write_conn
        )
        mock_get_connection.return_value.__exit__ = MagicMock(return_value=False)

        count = _fetch_candlesticks_for_markets(
            mock_conn,
            mock_client,
            "KXFED",
            ["KXFED-26JAN-T4.50"],
            [42],
        )

        assert count == 1
        mock_upsert_candlesticks.assert_called_once()
        assert mock_upsert_candlesticks.call_args[0][0] is mock_write_conn


class TestFilterMarketsMissingCandlesticks:
    """Tests for resumable backfill filtering."""

    def test_filters_out_markets_with_existing_candles(self, mock_db):
        mock_conn, mock_cursor = mock_db
        mock_cursor.fetchall.return_value = [
            {"market_id": 2, "latest_ts": datetime(2025, 1, 1, tzinfo=UTC)}
        ]

        tickers, ids = _filter_markets_missing_candlesticks(
            mock_conn,
            ["M1", "M2", "M3"],
            [1, 2, 3],
        )

        assert tickers == ["M1", "M3"]
        assert ids == [1, 3]


class TestBackfill:
    """Tests for the backfill orchestrator."""

    @patch(
        "lseg_toolkit.timeseries.prediction_markets.kalshi.extractor.sync_fomc_meetings"
    )
    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.extractor.KalshiClient")
    def test_backfill_seeds_platform(self, mock_client_cls, mock_sync_fomc):
        """Backfill should seed the Kalshi platform first."""
        mock_conn, mock_cursor = make_mock_conn(fetchone={"id": 1})

        mock_client = MagicMock()
        mock_client.list_markets.return_value = []
        mock_client_cls.return_value = mock_client

        backfill(mock_conn)

        mock_sync_fomc.assert_called_once_with(mock_conn)
        # Should have called seed_kalshi_platform (via SQL)
        calls = [str(c) for c in mock_cursor.execute.call_args_list]
        assert any("pm_platforms" in c for c in calls)


@pytest.mark.parametrize("stored", [True, False])
def test_failed_fomc_sync_falls_back_to_stored_meetings(stored, caplog):
    mock_conn, _ = make_mock_conn(fetchone={"id": 1})
    meetings = [{"id": 7, "meeting_date": date(2026, 3, 18)}] if stored else []
    with (
        patch.object(
            extractor, "sync_fomc_meetings", side_effect=DataRetrievalError("Fed down")
        ),
        patch.object(extractor, "get_fomc_meetings", return_value=meetings),
        patch.object(extractor, "KalshiClient") as client_cls,
    ):
        client_cls.return_value.list_markets.return_value = []
        if stored:
            assert daily_refresh(mock_conn)["platform_id"] == 1
            assert "using stored meetings" in caplog.text
        else:
            with pytest.raises(DataRetrievalError, match="Fed down"):
                daily_refresh(mock_conn)


class TestDailyRefresh:
    """Tests for the daily refresh orchestrator."""

    @patch(
        "lseg_toolkit.timeseries.prediction_markets.kalshi.extractor.sync_fomc_meetings"
    )
    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.extractor.KalshiClient")
    def test_daily_refresh_fetches_active_markets(
        self, mock_client_cls, mock_sync_fomc
    ):
        """Daily refresh should fetch active (not settled) markets."""
        mock_conn, _ = make_mock_conn(fetchone={"id": 1})

        mock_client = MagicMock()
        mock_client.list_markets.return_value = []
        mock_client_cls.return_value = mock_client

        daily_refresh(mock_conn)

        mock_sync_fomc.assert_called_once_with(mock_conn)
        # Every list_markets call should have status="active"
        for c in mock_client.list_markets.call_args_list:
            assert c.kwargs.get("status") == "active"

    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.extractor.upsert_markets")
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.kalshi.extractor.sync_fomc_meetings"
    )
    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.extractor.KalshiClient")
    def test_daily_refresh_populates_last_trade_time(
        self, mock_client_cls, mock_sync_fomc, mock_upsert_markets
    ):
        mock_conn, _ = make_mock_conn(fetchone={"id": 1})

        mock_client = MagicMock()
        mock_client.list_markets.return_value = [
            {
                "ticker": "KXFED-26MAR-T4.50",
                "title": "Fed rate above 4.50%",
                "status": "open",
                "open_time": "2025-12-01T14:00:00Z",
                "close_time": "2026-03-18T18:55:00Z",
            }
        ]
        trade_ts = datetime(2026, 3, 15, 19, 12, 7, tzinfo=UTC)
        mock_client.get_last_trade_time.return_value = trade_ts
        mock_client.get_candlesticks.return_value = []
        mock_client_cls.return_value = mock_client
        mock_upsert_markets.return_value = {"KXFED-26MAR-T4.50": 123}

        daily_refresh(mock_conn)

        mock_sync_fomc.assert_called_once_with(mock_conn)
        (market,) = mock_upsert_markets.call_args.args[1]
        assert market.last_trade_time == trade_ts


def test_numeric_zero_takes_precedence_over_legacy_fields():
    raw = {
        "ticker": "ABC",
        "volume_fp": 0,
        "volume": 10,
        "open_interest_fp": 0,
        "open_interest": 100,
        "last_price_dollars": 0,
        "last_price": 1,
        "settlement_value_dollars": 0,
    }
    market = parse_market(raw, platform_id=1)
    assert (
        market.volume
        == market.open_interest
        == market.last_price
        == market.settlement_value
        == 0
    )
    candle = parse_candlestick(
        {**raw, "end_period_ts": 123, "price": {"close_dollars": 0, "close": 0.5}},
        market_id=1,
    )
    assert candle.volume == candle.open_interest == candle.price_close == 0


def test_candle_connection_follows_caller_dsn():
    from lseg_toolkit.timeseries.prediction_markets.kalshi import extractor

    conn = MagicMock()
    conn.info.dsn = "dbname=test host=example.invalid"
    conn.info.password = ""
    client = MagicMock()
    client.get_candlesticks.return_value = [{"end_period_ts": 123}]
    with patch.object(extractor, "get_connection") as connect:
        assert _fetch_candlesticks_for_markets(conn, client, "FED", ["A"], [1]) == 1
        connect.assert_called_once_with(dsn=conn.info.dsn)


def test_incremental_sync_reconciles_settlement_and_reports_write_failure(mock_db):
    from lseg_toolkit.timeseries.prediction_markets.kalshi import extractor

    conn, cursor = mock_db
    latest = datetime(2025, 1, 1, tzinfo=UTC)
    cursor.fetchone.return_value = {"id": 1}
    cursor.fetchall.side_effect = [
        [{"market_ticker": "CLOSED", "id": 2}],
        [{"market_id": mid, "latest_ts": latest} for mid in [1, 2]],
    ]
    factory = MagicMock(side_effect=[MagicMock(), MagicMock()])
    raw = {"ticker": "OPEN", "status": "open", "close_time": "2025-01-02T15:00:00Z"}
    with (
        patch.object(extractor, "SERIES_TICKERS", ["FED"]),
        patch.object(extractor, "sync_fomc_meetings"),
        patch.object(
            extractor,
            "get_fomc_meetings",
            return_value=[{"meeting_date": datetime(2025, 1, 2).date(), "id": 33}],
        ) as meetings,
        patch.object(extractor, "KalshiClient") as cls,
        patch.object(extractor, "get_connection") as default,
        patch.object(extractor, "upsert_markets", return_value={"OPEN": 1}) as bulk,
        patch.object(extractor, "upsert_market", return_value=2) as save,
        patch.object(
            extractor,
            "upsert_candlesticks",
            side_effect=[RuntimeError("write failed"), 1],
        ) as candles,
    ):
        client = cls.return_value

        def list_markets(**kwargs):
            assert kwargs == {"series_ticker": "FED", "status": "active"}
            conn.commit.assert_called_once()
            return [raw]

        client.list_markets.side_effect = list_markets
        client.get_market.return_value = {
            **raw,
            "ticker": "CLOSED",
            "status": "finalized",
        }
        client.get_last_trade_time.return_value = latest
        client.get_candlesticks.return_value = [
            {"end_period_ts": int(latest.timestamp()) + 86400}
        ]
        result = daily_refresh(conn, connection_factory=factory)

    meetings.assert_called_once_with(conn)
    default.assert_not_called()
    client.get_market.assert_called_once_with("CLOSED")
    assert factory.call_count == 2
    assert candles.call_args_list[0].args[0] is not candles.call_args_list[1].args[0]
    assert result["failed_count"] == 1
    assert result["series"]["FED"]["failed_markets"] == ["OPEN"]
    assert result["series"]["FED"]["candlesticks"] == 1
    bulk.assert_called_once()
    assert [m.market_ticker for m in bulk.call_args.args[1]] == ["OPEN"]
    save.assert_called_once()
    assert save.call_args.args[1].status == "settled"
    assert save.call_args.args[1].fomc_meeting_id == 33
    assert save.call_args.args[0] is candles.call_args.args[0]
    assert [c.kwargs["start_ts"] for c in client.get_candlesticks.call_args_list] == [
        int(latest.timestamp()) - 86400
    ] * 2
    assert sum("MAX(ts)" in c.args[0] for c in cursor.execute.call_args_list) == 1


def test_resumable_backfill_includes_previously_partial_histories():
    tickers, ids = _filter_markets_missing_candlesticks(
        MagicMock(),
        ["partial", "complete", "new"],
        [1, 2, 3],
        latest={
            1: datetime(2026, 1, 1, tzinfo=UTC),
            2: datetime(2026, 1, 3, tzinfo=UTC),
        },
        closed_at={i: datetime(2026, 1, 2, tzinfo=UTC) for i in (1, 2, 3)},
    )
    assert (tickers, ids) == (["partial", "new"], [1, 3])


def test_delayed_final_candle_keeps_settlement_eligible_for_retry():
    client, writer = MagicMock(), MagicMock()
    client.get_candlesticks.return_value = [{"end_period_ts": 100}]
    market = parse_market(
        {
            "ticker": "LAG",
            "status": "settled",
            "last_trade_time": datetime.fromtimestamp(101, tz=UTC),
        },
        platform_id=1,
    )
    failures = []
    count = _fetch_candlesticks_for_markets(
        MagicMock(),
        client,
        "FED",
        ["LAG"],
        [1],
        settlements={1: market},
        connection_factory=writer,
        failed_markets=failures,
    )
    assert count == 0
    assert failures == ["LAG"]
    writer.assert_not_called()


def test_traded_finalization_without_trade_time_or_candles_defers_settlement():
    from lseg_toolkit.timeseries.prediction_markets.kalshi import extractor

    conn, cursor = make_mock_conn(fetchone={"id": 1})
    writer = MagicMock()
    cursor.fetchall.side_effect = [[{"market_ticker": "LAG", "id": 1}], []]
    with (
        patch.object(extractor, "SERIES_TICKERS", ["FED"]),
        patch.object(extractor, "sync_fomc_meetings"),
        patch.object(extractor, "get_fomc_meetings", return_value=[]),
        patch.object(extractor, "KalshiClient") as cls,
        patch.object(extractor, "upsert_market") as save,
    ):
        client = cls.return_value
        client.list_markets.return_value = []
        client.get_market.return_value = {
            "ticker": "LAG",
            "status": "finalized",
            "volume_fp": "42.00",
        }
        client.get_last_trade_time.return_value = None
        client.get_candlesticks.return_value = []
        result = daily_refresh(conn, connection_factory=writer)

    assert result["failed_markets"] == ["LAG"]
    assert result["series"]["FED"]["candlesticks"] == 0
    client.get_last_trade_time.assert_called_once_with("LAG")
    client.get_candlesticks.assert_called_once()
    save.assert_not_called()
    writer.assert_not_called()


def test_parse_market_compact_iso_date_and_tz_offset_fomc_linkage():
    from datetime import date

    from lseg_toolkit.timeseries.prediction_markets.kalshi import extractor

    market = parse_market(
        {
            "ticker": "KXFEDDECISION-25JAN",
            "open_time": "20250129",
            "close_time": "2025-01-29T23:00:00-05:00",
            "status": "open",
        },
        platform_id=1,
        series_id=10,
    )
    assert market.open_time is not None
    assert market.open_time.date() == date(2025, 1, 29)
    assert market.close_time is not None
    assert market.close_time.date() == date(2025, 1, 29)

    conn, cursor = make_mock_conn(fetchone={"id": 10})
    cursor.fetchall.side_effect = [[], []]
    captured = []

    def capture_upsert(_conn, markets):
        captured.extend(markets)
        return {m.market_ticker: 1 for m in markets}

    with (
        patch.object(extractor, "SERIES_TICKERS", ["KXFEDDECISION"]),
        patch.object(extractor, "sync_fomc_meetings"),
        patch.object(
            extractor,
            "get_fomc_meetings",
            return_value=[{"meeting_date": date(2025, 1, 29), "id": 77}],
        ),
        patch.object(extractor, "KalshiClient") as cls,
        patch.object(extractor, "upsert_markets", side_effect=capture_upsert),
    ):
        client = cls.return_value
        client.list_markets.return_value = [
            {
                "ticker": "KXFEDDECISION-25JAN",
                "close_time": "2025-01-29T23:00:00-05:00",
                "status": "open",
            }
        ]
        client.get_candlesticks.return_value = []
        daily_refresh(conn)

    assert len(captured) == 1
    assert captured[0].fomc_meeting_id == 77
