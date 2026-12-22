"""Tests for Polymarket public HTTP client."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import httpx
import pytest

from lseg_toolkit.timeseries.prediction_markets.polymarket.client import (
    PolymarketClient,
)

from .conftest import mock_json_response


class TestPolymarketClientInit:
    def test_defaults(self):
        client = PolymarketClient()
        assert "gamma-api.polymarket.com" in client.gamma_base_url
        assert "data-api.polymarket.com" in client.data_base_url


GET = "lseg_toolkit.timeseries.prediction_markets.polymarket.client.httpx.get"


def fetch(payloads, call):
    """Run one client call; return its result and each request's URL and params."""
    with patch(GET, side_effect=[mock_json_response(p) for p in payloads]) as get:
        result = call(PolymarketClient())
    return result, [(c.args[0], c.kwargs["params"]) for c in get.call_args_list]


class TestListings:
    def test_markets_follow_the_cursor(self):
        rows, calls = fetch(
            [
                {"markets": [{"id": "1"}, {"id": "2"}], "next_cursor": "NEXT"},
                {"markets": [{"id": "3"}]},
            ],
            lambda c: c.list_markets(closed=False),
        )
        assert [m["id"] for m in rows] == ["1", "2", "3"]
        url = "https://gamma-api.polymarket.com/markets/keyset"
        assert calls == [
            (url, {"closed": "false", "limit": 100}),
            (url, {"closed": "false", "limit": 100, "after_cursor": "NEXT"}),
        ]

    def test_markets_by_condition_include_closed_ones(self):
        """The API leaves closed markets out unless asked."""
        _, [(_, params)] = fetch(
            [{"markets": []}], lambda c: c.list_markets(condition_ids=["a", "b"])
        )
        assert params == {"condition_ids": ["a", "b"], "closed": "any", "limit": 100}

    def test_events_pass_filters(self):
        rows, [(url, params)] = fetch(
            [{"events": [{"slug": "fed-event"}]}],
            lambda c: c.list_events(
                limit=10,
                tag_id=159,
                related_tags=True,
                closed=False,
                order="volume",
                ascending=False,
            ),
        )
        assert rows == [{"slug": "fed-event"}]
        assert url == "https://gamma-api.polymarket.com/events/keyset"
        assert params == {
            "limit": 10,
            "tag_id": 159,
            "related_tags": "true",
            "closed": "false",
            "order": "volume",
            "ascending": "false",
        }

    def test_page_limit_is_visible(self, caplog):
        page = {"events": [{"id": "1"}], "next_cursor": "NEXT"}
        rows, calls = fetch([page], lambda c: c.list_events(max_pages=1))
        assert (rows, len(calls)) == ([{"id": "1"}], 1)
        assert "max_pages=1" in caplog.text

    def test_repeated_cursor_is_an_error(self):
        page = {"events": [{"id": "1"}], "next_cursor": "A"}
        with pytest.raises(RuntimeError, match="cycle"):
            fetch([page] * 3, lambda c: c.list_events())

    @pytest.mark.parametrize("kwargs", [{"limit": -1}, {"max_pages": 0}])
    def test_invalid_bounds_make_no_request(self, kwargs):
        with pytest.raises(ValueError):
            fetch([], lambda c: c.list_markets(**kwargs))


def test_search_public():
    data, [(_, params)] = fetch(
        [{"events": [{"slug": "fed-decision-in-april"}], "tags": []}],
        lambda c: c.search_public("fed decision", limit_per_type=5),
    )
    assert data["events"][0]["slug"] == "fed-decision-in-april"
    assert params["q"] == "fed decision"
    assert params["limit_per_type"] == 5
    assert params["search_tags"] == "true"
    assert params["search_profiles"] == "false"


class TestTrades:
    def test_page_and_cursor(self):
        (rows, cursor), [(url, params)] = fetch(
            [
                {
                    "data": [{"condition_id": "a"}],
                    "pagination": {"has_more": True, "next_cursor": "NEXT"},
                }
            ],
            lambda c: c.get_trades(condition_id=["a", "b"], cursor="THIS"),
        )
        assert (rows, cursor) == ([{"condition_id": "a"}], "NEXT")
        assert url == "https://data-api.polymarket.com/v2/trades"
        assert params == {
            "limit": 100,
            "condition": "a,b",
            "cursor": "THIS",
            "taker_only": "true",
        }

    def test_last_page_has_no_cursor(self):
        (_, cursor), [(_, params)] = fetch(
            [{"data": [], "pagination": {"has_more": False, "next_cursor": "X"}}],
            lambda c: c.get_trades(side="BUY", taker_only=False),
        )
        assert cursor is None
        assert params == {"limit": 100, "side": "BUY", "taker_only": "false"}

    @pytest.mark.parametrize(
        "rows,expected",
        [
            ([{"timestamp": 1774133887}], datetime.fromtimestamp(1774133887, tz=UTC)),
            ([], None),
        ],
    )
    def test_last_trade_time(self, rows, expected):
        latest, _ = fetch(
            [{"data": rows, "pagination": {"has_more": False}}],
            lambda c: c.get_last_trade_time(condition_id="a"),
        )
        assert latest == expected


class TestRetryBehavior:
    @patch("lseg_toolkit.timeseries.prediction_markets._http.time.sleep")
    @patch("lseg_toolkit.timeseries.prediction_markets.polymarket.client.httpx.get")
    def test_retries_on_429(self, mock_get, mock_sleep):
        error_resp = mock_json_response({}, 429)

        ok_resp = mock_json_response({"markets": []})

        mock_get.side_effect = [error_resp, ok_resp]

        client = PolymarketClient()
        markets = client.list_markets(max_pages=1)

        assert markets == []
        mock_sleep.assert_any_call(1)


def test_shared_transport_preserves_headers_throttle_and_timeout():
    http = MagicMock()
    http.get.return_value = httpx.Response(
        200,
        json={"events": []},
        request=httpx.Request("GET", "https://example.invalid"),
    )
    waits = []
    with PolymarketClient(
        http_client=http, sleep=waits.append, clock=lambda: 0
    ) as client:
        client.list_events()
        client.list_events()
    assert waits == [0.06]
    assert http.get.call_args.kwargs["timeout"] == 30
    assert http.get.call_args.kwargs["headers"]["Accept"] == "application/json"


@pytest.mark.parametrize("header,wait", [("7", 7), ("soon", 1), (None, 1)])
def test_rate_limited_request_waits_as_long_as_asked(header, wait):
    limited = mock_json_response({}, 429)
    if header:
        limited.headers["Retry-After"] = header
    http = MagicMock()
    http.get.side_effect = [limited, mock_json_response({"events": []})]
    waits = []
    client = PolymarketClient(http_client=http, sleep=waits.append)
    assert client.list_events() == []
    assert waits[0] == wait


def test_threads_share_the_rate_limit():
    http = MagicMock()
    http.get.side_effect = lambda *_, **__: mock_json_response({"events": []})
    waits = []
    client = PolymarketClient(http_client=http, sleep=waits.append, clock=lambda: 0)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: client.list_events(), range(20)))
    assert sorted(waits) == pytest.approx([0.06 * i for i in range(1, 20)])
