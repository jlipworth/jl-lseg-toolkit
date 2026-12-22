"""Tests for Kalshi HTTP client."""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import httpx
import pytest

from lseg_toolkit.timeseries.prediction_markets.kalshi.client import KalshiClient

from .conftest import mock_json_response


class TestKalshiClientInit:
    """Tests for client initialization."""

    def test_default_base_url(self):
        client = KalshiClient()
        assert "kalshi" in client.base_url

    def test_custom_base_url(self):
        client = KalshiClient(base_url="https://custom.api.com")
        assert client.base_url == "https://custom.api.com"


class TestListMarkets:
    """Tests for list_markets method."""

    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.client.httpx.get")
    def test_list_markets_by_series(self, mock_get):
        """Should fetch markets filtered by series_ticker."""
        mock_get.return_value = mock_json_response(
            {
                "markets": [
                    {
                        "ticker": "KXFED-26JAN-T4.50",
                        "title": "Fed rate above 4.50%",
                        "subtitle": "After Jan 2026 meeting",
                        "status": "settled",
                        "result": "yes",
                        "last_price": 0.97,
                        "volume": 1000,
                        "open_interest": 0,
                        "open_time": "2025-12-01T14:00:00Z",
                        "close_time": "2026-01-29T18:55:00Z",
                        "event_ticker": "KXFED-26JAN",
                        "series_ticker": "KXFED",
                    }
                ],
                "cursor": "",
            }
        )

        client = KalshiClient()
        markets = client.list_markets(series_ticker="KXFED", status="settled")

        assert len(markets) == 1
        assert markets[0]["ticker"] == "KXFED-26JAN-T4.50"
        mock_get.assert_called_once()
        call_kwargs = mock_get.call_args
        assert call_kwargs[1]["params"]["series_ticker"] == "KXFED"

    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.client.httpx.get")
    def test_list_markets_paginates(self, mock_get):
        """Should follow cursor for paginated results."""
        page1 = mock_json_response(
            {
                "markets": [{"ticker": "M1"}],
                "cursor": "next_page",
            }
        )

        page2 = mock_json_response(
            {
                "markets": [{"ticker": "M2"}],
                "cursor": "",
            }
        )

        mock_get.side_effect = [page1, page2]

        client = KalshiClient()
        markets = client.list_markets(series_ticker="KXFED")

        assert len(markets) == 2
        assert mock_get.call_count == 2

    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.client.httpx.get")
    def test_list_markets_maps_active_to_open(self, mock_get):
        """Client should translate legacy active filter to current API open filter."""
        mock_get.return_value = mock_json_response({"markets": [], "cursor": ""})

        client = KalshiClient()
        client.list_markets(series_ticker="KXFED", status="active")

        assert mock_get.call_args[1]["params"]["status"] == "open"


class TestGetCandlesticks:
    """Tests for get_candlesticks method."""

    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.client.httpx.get")
    def test_get_candlesticks(self, mock_get):
        """Should fetch candlesticks with start/end timestamps."""
        mock_get.return_value = mock_json_response(
            {
                "candlesticks": [
                    {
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
                ]
            }
        )

        client = KalshiClient()
        candles = client.get_candlesticks(
            series_ticker="KXFED",
            market_ticker="KXFED-26JAN-T4.50",
        )

        assert len(candles) == 1
        assert candles[0]["price"]["close"] == 0.97

    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.client.httpx.get")
    def test_get_candlesticks_empty(self, mock_get):
        """Should return empty list for markets with no trades."""
        mock_get.return_value = mock_json_response({"candlesticks": []})

        client = KalshiClient()
        candles = client.get_candlesticks(
            series_ticker="KXFED",
            market_ticker="KXFED-26JAN-T3.00",
        )

        assert candles == []


class TestArchiveAndBatches:
    def fetch(self, payload, call):
        client = KalshiClient(base_url="")
        with patch.object(client, "_get_json", return_value=payload) as get:
            return call(client), *get.call_args.args

    def test_archived_markets(self):
        rows, path, params = self.fetch(
            {"markets": [{"ticker": "FED-22SEP-T0.5"}], "cursor": ""},
            lambda c: c.list_historical_markets("KXFED"),
        )
        assert rows == [{"ticker": "FED-22SEP-T0.5"}]
        assert path == "/historical/markets"
        assert params == {"series_ticker": "KXFED", "limit": 1000}

    def test_archived_market(self):
        row, path, _ = self.fetch(
            {"market": {"ticker": "OLD"}}, lambda c: c.get_historical_market("OLD")
        )
        assert (row, path) == ({"ticker": "OLD"}, "/historical/markets/OLD")

    def test_archived_candles(self):
        rows, path, params = self.fetch(
            {"ticker": "OLD", "candlesticks": [{"end_period_ts": 1}]},
            lambda c: c.get_historical_candlesticks("OLD", start_ts=5, end_ts=9),
        )
        assert rows == [{"end_period_ts": 1}]
        assert path == "/historical/markets/OLD/candlesticks"
        assert params == {"start_ts": 5, "end_ts": 9, "period_interval": 1440}

    def test_candles_of_several_markets(self):
        rows, path, params = self.fetch(
            {"markets": [{"market_ticker": "A", "candlesticks": [{"x": 1}]}]},
            lambda c: c.get_candlesticks_batch(["A", "B"], start_ts=5, end_ts=9),
        )
        # An unknown ticker is left out of the response.
        assert rows == {"A": [{"x": 1}]}
        assert path == "/markets/candlesticks"
        assert params == {
            "market_tickers": "A,B",
            "start_ts": 5,
            "end_ts": 9,
            "period_interval": 1440,
        }


def test_requests_follow_the_rate_limit_after_a_burst():
    """Kalshi allows 12 requests at once, then 4 a second; stay just below."""
    now = [0.0]
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    http = MagicMock()
    http.get.return_value = mock_json_response({"trades": []})
    client = KalshiClient(http_client=http, sleep=sleep, clock=lambda: now[0])
    for _ in range(12):
        client.get_trades("A")
    assert waits == pytest.approx([0.26, 0.26])
    now[0] += 60
    for _ in range(10):
        client.get_trades("A")
    assert len(waits) == 2


class TestGetTrades:
    """Tests for trade history helpers."""

    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.client.httpx.get")
    def test_get_trades(self, mock_get):
        mock_get.return_value = mock_json_response(
            {
                "trades": [
                    {
                        "created_time": "2026-03-15T19:12:07.189355Z",
                        "yes_price_dollars": "0.0100",
                    }
                ]
            }
        )

        client = KalshiClient()
        trades = client.get_trades("KXFED-26MAR-T4.50")

        assert len(trades) == 1
        assert trades[0]["created_time"] == "2026-03-15T19:12:07.189355Z"

    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.client.httpx.get")
    def test_get_last_trade_time(self, mock_get):
        mock_get.return_value = mock_json_response(
            {"trades": [{"created_time": "2026-03-15T19:12:07.189355Z"}]}
        )

        client = KalshiClient()
        result = client.get_last_trade_time("KXFED-26MAR-T4.50")

        assert result == datetime(2026, 3, 15, 19, 12, 7, 189355, tzinfo=UTC)

    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.client.httpx.get")
    def test_get_last_trade_time_none_when_no_trades(self, mock_get):
        mock_get.return_value = mock_json_response({"trades": []})

        client = KalshiClient()
        result = client.get_last_trade_time("KXFED-26MAR-T4.50")

        assert result is None


class TestRetryBehavior:
    """Tests for retry on 429/5xx."""

    @patch("lseg_toolkit.timeseries.prediction_markets._http.time.sleep")
    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.client.httpx.get")
    def test_retries_on_429(self, mock_get, mock_sleep):
        """Should retry on 429 with exponential backoff."""
        error_resp = mock_json_response({}, 429)

        ok_resp = mock_json_response({"candlesticks": []})

        mock_get.side_effect = [error_resp, ok_resp]

        client = KalshiClient()
        candles = client.get_candlesticks("KXFED", "M1")

        assert candles == []
        assert mock_get.call_count == 2
        # Verify exponential backoff was used (2**0 = 1 second for first retry)
        mock_sleep.assert_any_call(1)

    @patch("lseg_toolkit.timeseries.prediction_markets._http.time.sleep")
    @patch("lseg_toolkit.timeseries.prediction_markets.kalshi.client.httpx.get")
    def test_retries_on_500(self, mock_get, mock_sleep):
        """Should retry on 5xx server errors."""
        error_resp = mock_json_response({}, 502)

        ok_resp = mock_json_response({"markets": [], "cursor": ""})

        mock_get.side_effect = [error_resp, ok_resp]

        client = KalshiClient()
        markets = client.list_markets(series_ticker="KXFED")

        assert markets == []
        assert mock_get.call_count == 2


def test_cursor_cycle_and_invalid_limit():
    client = KalshiClient()
    with patch.object(client, "_request") as request:
        with pytest.raises(ValueError):
            client.list_markets("FED", limit=0)
        request.assert_not_called()
        request.side_effect = [
            {"markets": [{"ticker": ticker}], "cursor": cursor}
            for ticker, cursor in zip("XYZ", "ABA", strict=True)
        ]
        with pytest.raises(RuntimeError, match="cycle"):
            client.list_markets("FED")
        assert request.call_count == 3


def test_transport_reuses_client_and_bounds_mixed_retries():
    request = httpx.Request("GET", "https://example.invalid")
    http = MagicMock()
    http.get.side_effect = [
        httpx.ReadTimeout("timeout"),
        httpx.Response(429, request=request),
        httpx.Response(503, request=request),
        httpx.ConnectError("unavailable"),
    ]
    waits = []
    clock = MagicMock(side_effect=range(10))
    with KalshiClient(http_client=http, sleep=waits.append, clock=clock) as client:
        with pytest.raises(httpx.ConnectError):
            client.list_markets("FED")
    assert http.get.call_count == 4
    assert waits == [1, 2, 4]
    http.close.assert_not_called()


def test_owned_transport_closes_on_error_and_never_retries_400():
    with patch("httpx.Client") as constructor:
        http = constructor.return_value
        http.get.return_value = httpx.Response(
            400, request=httpx.Request("GET", "https://example.invalid")
        )
        with pytest.raises(httpx.HTTPStatusError), KalshiClient() as client:
            client.list_markets("FED")
        http.get.assert_called_once()
        http.close.assert_called_once()
