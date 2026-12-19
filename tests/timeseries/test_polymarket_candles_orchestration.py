"""Tests for Polymarket trade->candlestick orchestration."""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import httpx
import pytest

from lseg_toolkit.timeseries.prediction_markets.polymarket.extractor import (
    _filter_condition_groups_missing_candles,
    _group_markets_by_condition,
    backfill_candlesticks,
)


def sample_market_rows() -> list[dict]:
    return [
        {
            "id": 101,
            "market_ticker": "POLY:cond-1:token-yes",
            "condition_id": "cond-1",
            "token_id": "token-yes",
            "status": "settled",
            "close_time": datetime(2026, 3, 20, 0, 0, tzinfo=UTC),
            "last_trade_time": datetime(2026, 3, 19, 23, 59, tzinfo=UTC),
        },
        {
            "id": 102,
            "market_ticker": "POLY:cond-1:token-no",
            "condition_id": "cond-1",
            "token_id": "token-no",
            "status": "settled",
            "close_time": datetime(2026, 3, 20, 0, 0, tzinfo=UTC),
            "last_trade_time": datetime(2026, 3, 19, 23, 59, tzinfo=UTC),
        },
        {
            "id": 201,
            "market_ticker": "POLY:cond-2:token-a",
            "condition_id": "cond-2",
            "token_id": "token-a",
            "status": "settled",
            "close_time": datetime(2026, 3, 21, 0, 0, tzinfo=UTC),
            "last_trade_time": None,
        },
    ]


class TestGroupingHelpers:
    def test_group_markets_by_condition(self):
        grouped = _group_markets_by_condition(sample_market_rows())
        assert sorted(grouped) == ["cond-1", "cond-2"]
        assert [row["id"] for row in grouped["cond-1"]] == [101, 102]

    def test_filter_condition_groups_missing_candles(self):
        conn = MagicMock()
        cursor = MagicMock()
        conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
        conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        cursor.fetchall.return_value = [{"market_id": 101}, {"market_id": 102}]

        grouped = _group_markets_by_condition(sample_market_rows())
        filtered = _filter_condition_groups_missing_candles(conn, grouped)

        assert list(filtered) == ["cond-2"]


class TestBackfillCandlesticks:
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.upsert_candlesticks"
    )
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.iter_condition_trades"
    )
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor._get_polymarket_markets_for_candles"
    )
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.seed_polymarket_platform"
    )
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.PolymarketClient"
    )
    def test_backfill_candlesticks_derives_and_upserts(
        self,
        mock_client_cls,
        mock_seed_platform,
        mock_get_markets,
        mock_iter_condition_trades,
        mock_upsert_candlesticks,
    ):
        mock_client_cls.return_value = MagicMock()
        mock_seed_platform.return_value = 2
        mock_get_markets.return_value = sample_market_rows()[:2]
        mock_iter_condition_trades.return_value = [
            MagicMock(
                token_id="token-yes",
                timestamp=datetime(2026, 3, 20, 10, 0, tzinfo=UTC),
                price=0.40,
                size=10.0,
                transaction_hash="0x1",
            ),
            MagicMock(
                token_id="token-no",
                timestamp=datetime(2026, 3, 20, 10, 5, tzinfo=UTC),
                price=0.60,
                size=12.0,
                transaction_hash="0x2",
            ),
        ]
        mock_upsert_candlesticks.return_value = 2

        conn = MagicMock()
        cursor = MagicMock()
        conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
        conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        cursor.fetchall.return_value = []

        summary = backfill_candlesticks(conn, max_pages_per_condition=3)

        assert summary["conditions"] == 1
        assert summary["markets"] == 2
        assert summary["candlesticks"] == 2
        mock_iter_condition_trades.assert_called_once()
        _, kwargs = mock_iter_condition_trades.call_args
        assert kwargs["condition_id"] == "cond-1"
        assert kwargs["max_pages"] == 3
        mock_upsert_candlesticks.assert_called_once()
        conn.commit.assert_called_once()


@pytest.mark.parametrize("deep_400", [True, False])
def test_incomplete_history_excludes_oldest_day_across_tokens(deep_400):
    from lseg_toolkit.timeseries.prediction_markets.polymarket import extractor

    conn = MagicMock()
    page = [
        {
            "conditionId": "cond-1",
            "asset": token,
            "timestamp": ts,
            "price": 0.4,
            "size": 10,
        }
        for token, ts in [
            ("token-yes", "2025-01-03T00:00:01Z"),
            ("token-no", "2025-01-02T10:00:00Z"),
            ("token-yes", "2025-01-01T23:30:00-05:00"),
        ]
    ]
    request = httpx.Request("GET", "https://example.invalid")
    error = httpx.HTTPStatusError(
        "offset", request=request, response=httpx.Response(400, request=request)
    )
    with (
        patch.object(extractor, "PolymarketClient") as cls,
        patch.object(extractor, "seed_polymarket_platform", return_value=2),
        patch.object(
            extractor,
            "_get_polymarket_markets_for_candles",
            return_value=sample_market_rows()[:2],
        ),
        patch.object(extractor, "upsert_candlesticks", return_value=1) as upsert,
    ):
        cls.return_value.get_trades.side_effect = [page, error]
        result = backfill_candlesticks(
            conn,
            missing_only=False,
            trade_limit=3,
            max_pages_per_condition=None if deep_400 else 1,
        )
    assert result["truncated_conditions"] == 1
    assert result["markets"] == 1
    (candle,) = upsert.call_args.args[1]
    assert candle.market_id == 101
    assert candle.ts == datetime(2025, 1, 3, tzinfo=UTC)
    assert cls.return_value.get_trades.call_count == (2 if deep_400 else 1)


@pytest.mark.parametrize("previously_stored", [False, True])
def test_truncated_condition_remains_eligible_for_missing_only_retry(previously_stored):
    from lseg_toolkit.timeseries.prediction_markets.polymarket import extractor

    conn = MagicMock()
    stored = {102} if previously_stored else set()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchall.side_effect = lambda: [{"market_id": mid} for mid in stored]

    def save(_conn, candles):
        stored.update(c.market_id for c in candles)
        return len(candles)

    def trade(token, day):
        return {
            "conditionId": "cond-1",
            "asset": token,
            "timestamp": f"2025-01-0{day}T12:00:00Z",
            "price": 0.5,
            "size": 1,
        }

    recent = [trade("token-yes", 3), trade("token-no", 3), trade("token-yes", 2)]
    if previously_stored:
        recent.pop(1)
    older = [trade("token-no", 1)]
    with (
        patch.object(extractor, "PolymarketClient") as cls,
        patch.object(extractor, "seed_polymarket_platform", return_value=2),
        patch.object(
            extractor,
            "_get_polymarket_markets_for_candles",
            return_value=sample_market_rows()[:2],
        ),
        patch.object(extractor, "upsert_candlesticks", side_effect=save) as upsert,
    ):
        cls.return_value.get_trades.side_effect = [recent, recent, older]
        first = backfill_candlesticks(
            conn, missing_only=True, trade_limit=len(recent), max_pages_per_condition=1
        )
        assert first["truncated_conditions"] == 1
        assert first["candlesticks"] == first["markets"] == 0
        upsert.assert_not_called()
        second = backfill_candlesticks(conn, missing_only=True, trade_limit=len(recent))
    assert second["conditions"] == 1
    assert second["truncated_conditions"] == 0
    assert second["candlesticks"] == len(recent) + 1
    assert stored == {101, 102}
    assert any(c.ts.day == 1 for c in upsert.call_args.args[1])
