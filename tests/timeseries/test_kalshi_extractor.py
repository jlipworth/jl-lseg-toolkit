"""Tests for Kalshi data extractor/orchestrator."""

from datetime import UTC, date, datetime
from unittest.mock import MagicMock, patch

import httpx
import pytest

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries.prediction_markets.kalshi import extractor
from lseg_toolkit.timeseries.prediction_markets.kalshi.extractor import (
    SERIES_TICKERS,
    _candle_batches,
    backfill,
    daily_refresh,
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
        mock_client.list_historical_markets.return_value = []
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
        mock_client.list_historical_markets.return_value = []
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
        mock_client.get_candlesticks_batch.return_value = {}
        mock_client_cls.return_value = mock_client
        mock_upsert_markets.return_value = {"KXFED-26MAR-T4.50": 123}

        daily_refresh(mock_conn, connection_factory=MagicMock())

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


DAY = 86_400
LATEST = datetime(2025, 1, 1, tzinfo=UTC)


class Sync:
    """Run the extractor against a stub API and a mock connection."""

    def __init__(self, *, stored=(), latest=(), save=None):
        self.conn, self.cursor = make_mock_conn(fetchone={"id": 1})
        self.cursor.fetchall.side_effect = [
            [
                {"volume": None, "last_trade_time": None, "id": i, **row}
                for i, row in enumerate(stored, start=100)
            ],
            [{"market_id": mid, "latest_ts": LATEST} for mid in latest],
        ]
        self.client = MagicMock()
        self.client.list_markets.return_value = []
        self.client.list_historical_markets.return_value = []
        self.client.get_last_trade_time.return_value = LATEST
        self.client.get_candlesticks_batch.side_effect = self.candles
        self.writers = MagicMock()
        self.writer = self.writers.return_value.__enter__.return_value
        self.save = save or (lambda _conn, candles: len(candles))

    def candles(self, tickers, start_ts):
        end = int(LATEST.timestamp()) + DAY
        return {ticker: [{"end_period_ts": end}] for ticker in tickers}

    def __call__(self, run=daily_refresh):
        def bulk(_conn, markets):
            return {m.market_ticker: i for i, m in enumerate(markets, start=1)}

        with (
            patch.object(extractor, "SERIES_TICKERS", ["FED"]),
            patch.object(extractor, "sync_fomc_meetings"),
            patch.object(
                extractor,
                "get_fomc_meetings",
                return_value=[{"meeting_date": date(2025, 1, 2), "id": 33}],
            ),
            patch.object(extractor, "KalshiClient") as cls,
            patch.object(extractor, "upsert_markets", side_effect=bulk) as self.bulk,
            patch.object(extractor, "upsert_market") as self.settle,
            patch.object(
                extractor, "upsert_candlesticks", side_effect=self.save
            ) as self.stored_candles,
        ):
            cls.return_value = self.client
            result = run(self.conn, connection_factory=self.writers)
        return result["series"]["FED"]


def raw_market(ticker, **fields):
    return {
        "ticker": ticker,
        "status": "active",
        "open_time": "2024-12-01T00:00:00Z",
        "close_time": "2025-01-02T15:00:00Z",
        "volume_fp": "10.00",
        "volume_24h_fp": "1.00",
        **fields,
    }


def not_found():
    request = httpx.Request("GET", "https://example.invalid")
    return httpx.HTTPStatusError(
        "gone", request=request, response=httpx.Response(404, request=request)
    )


def test_candle_connection_follows_caller_dsn():
    sync = Sync()
    sync.writers = None
    sync.client.list_markets.return_value = [raw_market("A")]
    sync.conn.info.dsn = "dbname=test host=example.invalid"
    sync.conn.info.password = ""
    with patch.object(extractor, "get_connection") as connect:
        assert sync()["candlesticks"] == 1
    connect.assert_called_once_with(dsn=sync.conn.info.dsn)


def test_daily_refresh_requests_all_candles_together():
    sync = Sync(latest=[1])
    sync.client.list_markets.return_value = [raw_market("A"), raw_market("B")]
    result = sync()
    assert result["candlesticks"] == 2
    sync.client.get_candlesticks_batch.assert_called_once_with(
        # B has no candle yet; A resumes a day before its latest one.
        ["B", "A"],
        start_ts=int(datetime(2024, 12, 1, tzinfo=UTC).timestamp()),
    )
    sync.writers.assert_called_once_with()
    assert sync.writer.transaction.call_count == 2


def test_one_failed_write_or_missing_ticker_leaves_the_others_stored():
    results = iter([RuntimeError("write failed"), 1])

    def save(_conn, _candles):
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result

    sync = Sync(save=save)
    sync.client.list_markets.return_value = [raw_market(t) for t in "ABC"]
    sync.client.get_candlesticks_batch.side_effect = lambda tickers, start_ts: (
        sync.candles([t for t in tickers if t != "C"], start_ts)
    )
    result = sync()
    assert result["candlesticks"] == 1
    assert sorted(result["failed_markets"]) == ["A", "C"]


def test_rejected_batch_is_split_and_an_outage_is_not():
    request = httpx.Request("GET", "https://example.invalid")

    def failing(status):
        def fetch(tickers, start_ts):
            if "BAD" in tickers:
                raise httpx.HTTPStatusError(
                    "no", request=request, response=httpx.Response(status)
                )
            return sync.candles(tickers, start_ts)

        return fetch

    for status, failed, calls in [(400, ["BAD"], 5), (503, ["A", "B", "BAD", "C"], 1)]:
        sync = Sync()
        sync.client.list_markets.return_value = [
            raw_market(t) for t in ("A", "B", "BAD", "C")
        ]
        sync.client.get_candlesticks_batch.side_effect = failing(status)
        assert sorted(sync()["failed_markets"]) == failed
        assert sync.client.get_candlesticks_batch.call_count == calls


def test_batches_respect_ticker_and_period_limits():
    end = 1_000 * DAY
    starts = {f"M{i}": end - 9 * DAY for i in range(150)} | {"OLD": 0}
    batches = list(_candle_batches(starts, end))
    assert sorted(t for tickers, _ in batches for t in tickers) == sorted(starts)
    for tickers, start in batches:
        assert start == min(starts[t] for t in tickers)
        assert len(tickers) <= 100
        assert len(tickers) * ((end - start) // DAY + 1) <= 10_000


@pytest.mark.parametrize(
    "fields,stored,looked_up",
    [
        ({}, {"volume": 10, "last_trade_time": LATEST}, True),
        ({"volume_24h_fp": "0.00"}, {"volume": 10, "last_trade_time": LATEST}, False),
        ({"volume_24h_fp": "0.00"}, {"volume": 9, "last_trade_time": LATEST}, True),
        ({"volume_24h_fp": "0.00"}, {"volume": 10}, True),
        ({"volume_24h_fp": "0.00"}, None, True),
        ({"volume_24h_fp": "0.00", "volume_fp": "0.00"}, None, False),
    ],
)
def test_last_trade_is_requested_only_when_it_may_have_changed(
    fields, stored, looked_up
):
    sync = Sync(stored=[{"market_ticker": "A", **stored}] if stored else [])
    sync.client.list_markets.return_value = [raw_market("A", **fields)]
    sync()
    assert sync.client.get_last_trade_time.called is looked_up
    (market,) = sync.bulk.call_args.args[1]
    known = looked_up or (stored or {}).get("last_trade_time")
    assert market.last_trade_time == (LATEST if known else None)


@pytest.mark.parametrize("archived", [False, True])
def test_settled_market_is_published_with_its_last_candles(archived):
    sync = Sync(stored=[{"market_ticker": "DONE"}], latest=[100])
    settled = raw_market("DONE", status="finalized", result="yes")
    if archived:
        sync.client.get_market.side_effect = not_found()
        sync.client.get_historical_market.return_value = settled
        sync.client.get_historical_candlesticks.return_value = [
            {"end_period_ts": int(LATEST.timestamp()) + DAY}
        ]
    else:
        sync.client.get_market.return_value = settled
    result = sync()
    assert (result["failed_markets"], result["candlesticks"]) == ([], 1)
    # Trades and batch candles do not cover archived markets.
    assert sync.client.get_last_trade_time.called is not archived
    assert sync.client.get_candlesticks_batch.called is not archived
    assert sync.bulk.call_args.args[1] == []
    writer, market = sync.settle.call_args.args
    assert writer is sync.stored_candles.call_args.args[0] is sync.writer
    assert (market.status, market.result, market.fomc_meeting_id) == (
        "settled",
        "yes",
        33,
    )


def test_backfill_includes_archived_markets_once():
    sync = Sync()
    done = {"status": "finalized"}
    sync.client.list_markets.return_value = [raw_market("NEW", **done)]
    sync.client.list_historical_markets.return_value = [
        raw_market("NEW", **done),
        raw_market("OLD", **done),
    ]
    sync.client.get_historical_candlesticks.return_value = [{"end_period_ts": 1}]
    result = sync(backfill)
    assert (result["markets"], result["candlesticks"]) == (2, 2)
    sync.client.get_historical_candlesticks.assert_called_once_with(
        "OLD", start_ts=int(datetime(2024, 12, 1, tzinfo=UTC).timestamp())
    )


@pytest.mark.parametrize(
    "last_trade,candles",
    [
        # The candles can lag behind the settlement.
        (LATEST, [{"end_period_ts": int(LATEST.timestamp()) - 1}]),
        (None, []),
    ],
)
def test_incomplete_final_candles_defer_the_settlement(last_trade, candles):
    sync = Sync(stored=[{"market_ticker": "LAG"}])
    sync.client.get_market.return_value = raw_market("LAG", status="finalized")
    sync.client.get_last_trade_time.return_value = last_trade
    sync.client.get_candlesticks_batch.side_effect = None
    sync.client.get_candlesticks_batch.return_value = {"LAG": candles}
    result = sync()
    assert (result["failed_markets"], result["candlesticks"]) == (["LAG"], 0)
    sync.settle.assert_not_called()
    sync.stored_candles.assert_not_called()


def test_backfill_resumes_only_incomplete_histories():
    sync = Sync(latest=[1, 2])
    done = {"status": "finalized"}
    sync.client.list_markets.return_value = [
        raw_market("PARTIAL", **done),
        raw_market("COMPLETE", **done, close_time="2025-01-01T00:00:00Z"),
        raw_market("NEW", **done),
        raw_market("OPEN"),
    ]
    sync(backfill)
    (call,) = sync.client.get_candlesticks_batch.call_args_list
    assert call.args == (["NEW", "PARTIAL"],)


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
        client.get_candlesticks_batch.return_value = {}
        daily_refresh(conn, connection_factory=MagicMock())

    assert len(captured) == 1
    assert captured[0].fomc_meeting_id == 77
