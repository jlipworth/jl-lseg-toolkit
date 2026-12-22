"""Tests for Polymarket extractor/orchestrator."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import httpx
import pytest

from lseg_toolkit.timeseries.prediction_markets.polymarket import extractor
from lseg_toolkit.timeseries.prediction_markets.polymarket.extractor import (
    FED_DISCOVERY_QUERIES,
    FED_TAG_ID,
    _group_markets_by_condition,
    backfill,
    backfill_candlesticks,
    backfill_fed_discovery,
    backfill_with_candlesticks,
    build_market_ticker,
    cleanup_stale_active_statuses,
    daily_refresh,
    discover_fed_event_summaries,
    discover_fed_events,
    discover_fed_markets,
    extract_event_markets,
    is_fed_discovery_match,
    parse_series,
    parse_token_markets,
)

from .conftest import make_mock_conn, tracking_transaction


def sample_gamma_market() -> dict:
    return {
        "question": "Will the Fed cut in September?",
        "conditionId": "cond-1",
        "slug": "will-the-fed-cut-in-september",
        "startDate": "2026-03-01T12:00:00Z",
        "endDate": "2026-09-16T18:00:00Z",
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["0.42", "0.58"]',
        "clobTokenIds": '["token-yes", "token-no"]',
        "volume": 17745616.79,
        "volumeNum": 17745617,
        "active": True,
        "closed": False,
        "archived": False,
        "events": [
            {
                "slug": "fed-september-2026-decision",
                "title": "Fed September 2026 Decision",
            }
        ],
    }


class TestTickerHelpers:
    def test_build_market_ticker(self):
        assert build_market_ticker("cond-1", "token-1") == "POLY:cond-1:token-1"


class TestParseSeries:
    def test_parse_series_uses_event_slug(self):
        series = parse_series(sample_gamma_market(), platform_id=2)
        assert series.series_ticker == "fed-september-2026-decision"
        assert series.title == "Fed September 2026 Decision"
        assert series.category == "prediction_markets"


class TestParseTokenMarkets:
    def test_parse_token_markets_creates_one_row_per_outcome(self):
        markets = parse_token_markets(
            sample_gamma_market(), platform_id=2, series_id=10
        )

        assert len(markets) == 2
        assert markets[0].market_ticker == "POLY:cond-1:token-yes"
        assert markets[0].platform_market_id == "token-yes"
        assert markets[0].condition_id == "cond-1"
        assert markets[0].event_ticker == "cond-1"
        assert markets[0].outcome_label == "Yes"
        assert markets[0].subtitle == "Yes"
        assert markets[0].event_slug == "fed-september-2026-decision"
        assert markets[0].question_slug == "will-the-fed-cut-in-september"
        assert markets[0].last_price == 0.42
        assert markets[0].volume == 17745617
        assert markets[0].status == "active"

    @pytest.mark.parametrize(
        "prices,resolved,results",
        [
            ('["1", "0"]', True, ("yes", "no")),
            ('["0", "1"]', True, ("no", "yes")),
            # A tie pays both sides half.
            ('["0.5", "0.5"]', True, (None, None)),
            (None, True, (None, None)),
            # Trading at the limit is not a resolution.
            ('["1", "0"]', False, (None, None)),
        ],
    )
    def test_result_comes_from_the_resolved_prices(self, prices, resolved, results):
        raw = sample_gamma_market() | {
            "closed": True,
            "outcomePrices": prices,
            "umaResolutionStatus": "resolved" if resolved else "proposed",
        }
        markets = parse_token_markets(raw, platform_id=2)
        assert tuple(m.result for m in markets) == results
        assert {m.status for m in markets} == {"settled" if resolved else "closed"}

    def test_partial_market_does_not_specify_active_status(self):
        raw = sample_gamma_market()
        del raw["active"]
        for market in parse_token_markets(raw, platform_id=2):
            assert market.status == "active"
            assert "status" not in market.model_fields_set

    def test_parse_token_markets_parses_timestamps(self):
        markets = parse_token_markets(
            sample_gamma_market(), platform_id=2, series_id=10
        )
        assert markets[0].open_time == datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
        assert markets[0].close_time == datetime(2026, 9, 16, 18, 0, tzinfo=UTC)

    def test_parse_token_markets_closed_beats_active_for_status(self):
        raw = sample_gamma_market() | {"active": True, "closed": True}
        markets = parse_token_markets(raw, platform_id=2, series_id=10)
        assert all(m.status == "closed" for m in markets)

    def test_parse_token_markets_rounds_volume_from_volume_when_volume_num_missing(
        self,
    ):
        raw = sample_gamma_market()
        raw.pop("volumeNum")
        raw["volume"] = 123.6

        markets = parse_token_markets(raw, platform_id=2, series_id=10)

        assert all(m.volume == 124 for m in markets)


def sample_fed_event() -> dict:
    return {
        "id": "75478",
        "slug": "fed-decision-in-april",
        "title": "Fed decision in April?",
        "description": (
            "The Federal Open Market Committee (FOMC) sets the federal funds rate."
        ),
        "startDate": "2025-11-13T00:40:50.267805Z",
        "endDate": "2026-04-29T00:00:00Z",
        "volume": 17745616.79,
        "volume24hr": 1733990.25,
        "tags": [{"id": 159, "slug": "fed", "label": "Fed"}],
        "markets": [sample_gamma_market()],
    }


class TestDiscoveryHelpers:
    def test_is_fed_discovery_match_true_for_fomc_event(self):
        assert is_fed_discovery_match(sample_fed_event()) is True

    def test_is_fed_discovery_match_false_for_federal_charge(self):
        raw = {
            "slug": "will-trump-face-a-federal-charge",
            "title": "Will Trump face a federal charge?",
            "description": "This market resolves based on a federal criminal charge.",
            "tags": [],
            "markets": [],
        }
        assert is_fed_discovery_match(raw) is False

    def test_extract_event_markets_attaches_event_context(self):
        markets = extract_event_markets([sample_fed_event()])
        assert len(markets) == 1
        assert markets[0]["events"][0]["slug"] == "fed-decision-in-april"
        assert markets[0]["conditionId"] == "cond-1"


class TestDiscovery:
    def test_default_discovery_queries_match_curated_macro_rates_seed_list(self):
        assert FED_DISCOVERY_QUERIES == (
            "fed",
            "fomc",
            "federal reserve",
            "rate cut",
            "interest rate",
            "fed funds",
            "powell",
            "cpi",
            "inflation",
            "recession",
        )

    def test_discover_fed_events_dedupes_search_and_tag_expansion(self):
        client = MagicMock()
        # The API returns tag IDs as strings.
        client.search_public.return_value = {
            "events": [sample_fed_event()],
            "tags": [
                {"id": "159", "slug": "fed", "label": "Fed"},
                {"id": str(FED_TAG_ID), "slug": "fed-rates", "label": "Fed Rates"},
                {"id": "7", "slug": "sports", "label": "Sports"},
            ],
        }
        client.list_events.return_value = [sample_fed_event()]

        events = discover_fed_events(
            client=client, queries=("fed decision", "fomc"), closed=False
        )

        assert [e["slug"] for e in events] == ["fed-decision-in-april"]
        filters = {
            "related_tags": True,
            "closed": False,
            "order": "volume",
            "ascending": False,
        }
        # The Fed tag is always listed in full, a tag found by search is not.
        assert [c.kwargs for c in client.list_events.call_args_list] == [
            {"tag_id": FED_TAG_ID, "max_pages": None, **filters},
            {"tag_id": 159, "max_pages": 1, **filters},
        ]

    def test_discovery_without_search_uses_only_the_fed_tag(self):
        client = MagicMock()
        client.list_events.return_value = [sample_fed_event()]
        assert len(discover_fed_events(client=client, queries=())) == 1
        client.search_public.assert_not_called()
        client.list_events.assert_called_once()

    def test_discover_fed_markets_returns_nested_market_rows(self):
        client = MagicMock()
        client.search_public.return_value = {
            "events": [sample_fed_event()],
            "tags": [{"id": 159, "slug": "fed", "label": "Fed"}],
        }
        client.list_events.return_value = []

        markets = discover_fed_markets(
            client=client,
            queries=("fed decision",),
            limit_per_type=5,
            max_event_pages=1,
        )

        assert len(markets) == 1
        assert markets[0]["events"][0]["slug"] == "fed-decision-in-april"
        assert markets[0]["conditionId"] == "cond-1"

    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.get_fomc_meetings"
    )
    def test_discover_fed_event_summaries_adds_resolution_and_fomc_suggestion(
        self,
        mock_get_fomc_meetings,
    ):
        client = MagicMock()
        client.search_public.return_value = {
            "events": [sample_fed_event()],
            "tags": [{"id": 159, "slug": "fed", "label": "Fed"}],
        }
        client.list_events.return_value = []
        mock_get_fomc_meetings.return_value = [
            {"id": 1149, "meeting_date": datetime(2026, 4, 29, tzinfo=UTC).date()}
        ]

        summaries = discover_fed_event_summaries(
            conn=MagicMock(),
            client=client,
            queries=("fed decision",),
            limit_per_type=5,
            max_event_pages=1,
        )

        assert len(summaries) == 1
        assert summaries[0]["event_slug"] == "fed-decision-in-april"
        assert summaries[0]["family"] == "fomc_decision"
        assert summaries[0]["suggested_fomc_meeting_id"] == 1149


class TestBackfill:
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.PolymarketClient"
    )
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.upsert_markets"
    )
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.upsert_series"
    )
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.seed_polymarket_platform"
    )
    def test_backfill_seeds_platform_and_upserts_markets(
        self,
        mock_seed_platform,
        mock_upsert_series,
        mock_upsert_markets,
        mock_client_cls,
    ):
        mock_seed_platform.return_value = 2
        mock_upsert_series.return_value = 10

        mock_client = MagicMock()
        mock_client.list_markets.return_value = [sample_gamma_market()]
        mock_client_cls.return_value = mock_client

        mock_conn = MagicMock()

        summary = backfill(mock_conn, max_pages=1)

        assert summary["platform_id"] == 2
        assert summary["series"] == 1
        assert summary["markets"] == 2
        mock_client.list_markets.assert_called_once_with(closed=False, max_pages=1)
        mock_upsert_markets.assert_called_once()
        assert [m.series_id for m in mock_upsert_markets.call_args.args[1]] == [10, 10]
        mock_conn.commit.assert_called_once()


OLD = datetime(2026, 3, 1, tzinfo=UTC)
TRADED = datetime(2026, 3, 21, 16, 11, 2, tzinfo=UTC)


def gamma(condition, **fields):
    return {
        **sample_gamma_market(),
        "conditionId": condition,
        "clobTokenIds": [f"{condition}-yes", f"{condition}-no"],
        "volumeNum": 100,
        "volume24hr": None,
        **fields,
    }


def stored_rows(condition, **fields):
    return [
        {
            "condition_id": condition,
            "token_id": f"{condition}-{side}",
            "status": "active",
            "volume": 100,
            "last_trade_time": OLD,
            **fields,
        }
        for side in ("yes", "no")
    ]


class Refresh:
    """Run the daily refresh against a stub API and a mock connection."""

    def __init__(self, listed=(), stored=(), reconciled=()):
        self.conn, self.cursor = make_mock_conn(fetchone={"id": 2}, fetchall=stored)
        self.events = tracking_transaction(self.conn)
        self.client = MagicMock()
        self.client.list_events.return_value = [
            {**sample_fed_event(), "markets": list(listed)}
        ]
        self.client.list_markets.return_value = list(reconciled)
        self.client.get_trades.side_effect = self.trades
        self.looked_up = []

    def trades(self, *, condition_id, **_):
        # No transaction stays open during requests.
        assert self.events in ([], ["begin", "commit"])
        self.looked_up.append(condition_id)
        rows = [
            {
                "condition_id": condition_id,
                "token_id": f"{condition_id}-{side}",
                "timestamp": TRADED.timestamp(),
                "price": 0.4,
                "size": 1,
            }
            for side in ("yes", "no")
        ]
        return rows, None

    def __call__(self, **kwargs):
        with (
            patch.object(extractor, "PolymarketClient", return_value=self.client),
            patch.object(extractor, "upsert_markets") as upsert,
        ):
            self.client.__enter__.return_value = self.client
            self.summary = daily_refresh(self.conn, **kwargs)
        return {m.token_id: m for c in upsert.call_args_list for m in c.args[1]}


class TestDailyRefresh:
    def test_lists_open_fed_events_and_stores_trade_times(self):
        run = Refresh([gamma("a", volume24hr=5)])
        saved = run()
        run.client.list_events.assert_called_once_with(
            tag_id=FED_TAG_ID, related_tags=True, closed=False, max_pages=None
        )
        run.client.list_markets.assert_not_called()
        assert [m.last_trade_time for m in saved.values()] == [TRADED, TRADED]
        assert run.summary["markets"] == 2
        assert run.summary["failed_conditions"] == []

    def test_every_open_market_on_request(self):
        run = Refresh(reconciled=[gamma("a")])
        assert set(run(all_markets=True, max_pages=3)) == {"a-yes", "a-no"}
        run.client.list_events.assert_not_called()
        run.client.list_markets.assert_called_once_with(closed=False, max_pages=3)

    @pytest.mark.parametrize(
        "fields,stored,looked_up",
        [
            ({"volume24hr": 5}, stored_rows("a"), True),
            ({}, stored_rows("a"), False),
            ({}, stored_rows("a", volume=99), True),
            ({}, stored_rows("a", last_trade_time=None), True),
            ({}, [], True),
            ({"volumeNum": 0}, [], False),
        ],
    )
    def test_trades_are_requested_only_when_they_may_have_changed(
        self, fields, stored, looked_up
    ):
        run = Refresh([gamma("a", **fields)], stored)
        saved = run()
        assert run.looked_up == (["a"] if looked_up else [])
        expected = TRADED if looked_up else (OLD if stored else None)
        # The stored time lets the new price through the upsert.
        assert {m.last_trade_time for m in saved.values()} == {expected}

    def test_stored_market_that_left_the_list_is_settled(self):
        settled = gamma(
            "gone",
            closed=True,
            umaResolutionStatus="resolved",
            outcomePrices=["1", "0"],
        )
        run = Refresh(
            [gamma("a")],
            [
                *stored_rows("a"),
                *stored_rows("gone"),
                *stored_rows("done", status="settled"),
            ],
            [settled],
        )
        saved = run()
        run.client.list_markets.assert_called_once_with(condition_ids=["gone"])
        assert (saved["gone-yes"].status, saved["gone-yes"].result) == (
            "settled",
            "yes",
        )
        assert "done-yes" not in saved

    def test_closed_markets_of_open_events_are_optional(self):
        listed = [gamma("open"), gamma("closed", closed=True)]
        assert set(Refresh(listed)()) == {"open-yes", "open-no"}
        run = Refresh(listed)
        assert len(run(include_closed=True)) == 4
        assert run.client.list_events.call_args.kwargs["closed"] is None
        # A stored market is updated when it closes inside an open event.
        assert len(Refresh(listed, stored_rows("closed"))()) == 4

    def test_failed_trade_lookup_leaves_only_that_market_for_the_next_run(self):
        run = Refresh([gamma("a"), gamma("b")])

        def fail(*, condition_id, **kwargs):
            if condition_id == "a":
                raise httpx.ConnectError("down")
            return run.trades(condition_id=condition_id, **kwargs)

        run.client.get_trades.side_effect = fail
        assert set(run()) == {"b-yes", "b-no"}
        assert run.summary["failed_conditions"] == ["a"]


class TestFedDiscoveryBackfill:
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.PolymarketClient"
    )
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.upsert_markets"
    )
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.upsert_series"
    )
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.seed_polymarket_platform"
    )
    def test_backfill_fed_discovery(
        self,
        mock_seed_platform,
        mock_upsert_series,
        mock_upsert_markets,
        mock_client_cls,
    ):
        mock_seed_platform.return_value = 2
        mock_upsert_series.return_value = 10

        mock_client = MagicMock()
        mock_client.search_public.return_value = {
            "events": [sample_fed_event()],
            "tags": [{"id": 159, "slug": "fed", "label": "Fed"}],
        }
        mock_client.list_events.return_value = []
        mock_client_cls.return_value = mock_client

        mock_conn = MagicMock()

        summary = backfill_fed_discovery(
            mock_conn,
            queries=("fed decision",),
            limit_per_type=5,
            max_event_pages=1,
            active=True,
            closed=False,
        )

        assert summary["platform_id"] == 2
        assert summary["series"] == 1
        assert summary["markets"] == 2
        mock_upsert_markets.assert_called_once()
        mock_conn.commit.assert_called_once()


class TestCleanupStaleActiveStatuses:
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.seed_polymarket_platform"
    )
    def test_cleanup_marks_past_close_active_rows_closed_or_settled(
        self,
        mock_seed_platform,
    ):
        mock_seed_platform.return_value = 2
        mock_conn, mock_cursor = make_mock_conn(rowcount=7)

        summary = cleanup_stale_active_statuses(mock_conn)

        assert summary["updated_markets"] == 7
        mock_cursor.execute.assert_called_once()
        sql = mock_cursor.execute.call_args.args[0]
        assert "UPDATE pm_markets" in sql
        assert "status = CASE" in sql
        mock_conn.commit.assert_called_once()


@pytest.mark.parametrize(
    "tokens", [None, [], ["yes"], ["yes", None], ["yes", " "], ["yes", "yes"], [1, "1"]]
)
def test_missing_misaligned_or_duplicate_tokens_are_skipped(tokens):
    assert (
        parse_token_markets(
            {**sample_gamma_market(), "clobTokenIds": tokens}, platform_id=1
        )
        == []
    )


def test_search_and_tag_expansion_filter_events_and_nested_markets():
    client = MagicMock()
    event = sample_fed_event()
    market = sample_gamma_market()
    client.search_public.return_value = {
        "events": [
            {**event, "slug": "closed", "closed": True},
            {**event, "slug": "inactive", "active": False},
            {
                **event,
                "slug": "search",
                "markets": [market, {**market, "conditionId": "old", "closed": True}],
            },
        ]
    }
    client.list_events.return_value = [{**event, "slug": "tag", "active": False}]
    events = discover_fed_events(client, queries=["fed"], active=True, closed=False)
    assert [e["slug"] for e in events] == ["search"]
    assert events[0]["markets"] == [market]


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

        conn, _ = make_mock_conn()

        summary = backfill_candlesticks(conn, max_pages_per_condition=3)
        assert summary["failed_conditions"] == []

        assert summary["conditions"] == 1
        assert summary["markets"] == 2
        assert summary["candlesticks"] == 2
        mock_iter_condition_trades.assert_called_once()
        _, kwargs = mock_iter_condition_trades.call_args
        assert kwargs["condition_id"] == "cond-1"
        assert kwargs["max_pages"] == 3
        mock_upsert_candlesticks.assert_called_once()
        conn.commit.assert_called_once()


def raw_trade(token, timestamp):
    return {
        "condition_id": "cond-1",
        "token_id": token,
        "timestamp": timestamp,
        "price": 0.4,
        "size": 10,
    }


class Candles:
    """Run the candle backfill against stub trades and stored candle times."""

    def __init__(self, trades, *, latest=None, rows=None, cursor=None):
        self.conn, self.db = make_mock_conn(
            fetchall=[
                {"market_id": mid, "latest_ts": ts}
                for mid, ts in (latest or {}).items()
            ]
        )
        self.rows = sample_market_rows()[:2] if rows is None else rows
        self.client = MagicMock()
        self.client.__enter__.return_value = self.client
        self.client.get_trades.return_value = (trades, cursor)

    def __call__(self, **kwargs):
        with (
            patch.object(extractor, "PolymarketClient", return_value=self.client),
            patch.object(extractor, "seed_polymarket_platform", return_value=2),
            patch.object(
                extractor,
                "_get_polymarket_markets_for_candles",
                return_value=self.rows,
            ),
            patch.object(
                extractor, "upsert_candlesticks", side_effect=lambda _, c: len(c)
            ) as upsert,
        ):
            self.summary = backfill_candlesticks(self.conn, **kwargs)
        return [(c.market_id, c.ts) for x in upsert.call_args_list for c in x.args[1]]


def utc(year, month, day):
    return datetime(year, month, day, tzinfo=UTC)


def test_incomplete_history_excludes_oldest_day_across_tokens():
    run = Candles(
        [
            raw_trade("token-yes", "2025-01-03T00:00:01Z"),
            raw_trade("token-no", "2025-01-02T10:00:00Z"),
            raw_trade("token-yes", "2025-01-01T23:30:00-05:00"),
        ],
        cursor="NEXT",
    )
    saved = run(missing_only=False, max_pages_per_condition=1)
    assert saved == [(101, utc(2025, 1, 3))]
    assert run.summary["truncated_conditions"] == 1
    assert run.summary["markets"] == 1


class TestIncrementalCandles:
    LATEST = {101: utc(2026, 3, 17), 102: utc(2026, 3, 18)}

    def test_resumes_at_the_last_stored_day(self):
        run = Candles(
            [
                raw_trade("token-yes", "2026-03-19T12:00:00Z"),
                raw_trade("token-no", "2026-03-18T12:00:00Z"),
                raw_trade("token-yes", "2026-03-17T12:00:00Z"),
            ],
            latest=self.LATEST,
            cursor="NEXT",
        )
        assert sorted(run()) == [(101, utc(2026, 3, 19)), (102, utc(2026, 3, 18))]
        run.client.get_trades.assert_called_once()
        assert run.summary["truncated_conditions"] == 0

    def test_gap_after_the_stored_days_is_not_hidden(self):
        """Storing the newest days would move the resume point past the gap."""
        run = Candles(
            [
                raw_trade("token-yes", "2026-03-20T12:00:00Z"),
                raw_trade("token-no", "2026-03-19T12:00:00Z"),
            ],
            latest=self.LATEST,
            cursor="NEXT",
        )
        assert run(max_pages_per_condition=1) == []
        assert run.summary["truncated_conditions"] == 1

    @pytest.mark.parametrize(
        "fields,skipped",
        [
            ({}, True),
            ({"status": "closed"}, False),
            ({"last_trade_time": None}, False),
            ({"last_trade_time": datetime(2026, 3, 20, 1, tzinfo=UTC)}, False),
        ],
    )
    def test_settled_condition_is_skipped_once_covered(self, fields, skipped):
        rows = [{**row, **fields} for row in sample_market_rows()[:2]]
        run = Candles([], latest=dict.fromkeys((101, 102), utc(2026, 3, 19)), rows=rows)
        run()
        assert run.client.get_trades.called is not skipped

    def test_unfinished_day_is_left_for_later(self):
        now = datetime.now(UTC)
        yesterday = now - timedelta(days=1)
        run = Candles(
            [
                raw_trade("token-yes", now.timestamp()),
                raw_trade("token-yes", yesterday.timestamp()),
            ]
        )
        day = yesterday.replace(hour=0, minute=0, second=0, microsecond=0)
        assert run() == [(101, day)]

    def test_failed_condition_does_not_stop_the_others(self):
        run = Candles([], rows=sample_market_rows())

        def trades(*, condition_id, **_):
            if condition_id == "cond-1":
                raise httpx.ConnectError("down")
            return [raw_trade("token-a", "2026-03-19T12:00:00Z")], None

        run.client.get_trades.side_effect = trades
        assert run() == [(201, utc(2026, 3, 19))]
        assert run.summary["failed_conditions"] == ["cond-1"]


@pytest.mark.parametrize("previously_stored", [False, True])
def test_truncated_condition_remains_eligible_for_missing_only_retry(
    previously_stored, mock_db
):
    conn, cursor = mock_db
    stored = {102} if previously_stored else set()
    cursor.fetchall.side_effect = lambda: [
        {"market_id": mid, "latest_ts": utc(2025, 1, 3)} for mid in stored
    ]

    def save(_conn, candles):
        stored.update(c.market_id for c in candles)
        return len(candles)

    def trade(token, day):
        return raw_trade(token, f"2025-01-0{day}T12:00:00Z")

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
        client = cls.return_value.__enter__.return_value
        client.get_trades.side_effect = [(recent, "A"), (recent, "A"), (older, None)]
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


class TestBackfillWithCandlesticks:
    @patch(
        "lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.backfill_candlesticks"
    )
    @patch("lseg_toolkit.timeseries.prediction_markets.polymarket.extractor.backfill")
    def test_runs_metadata_then_candles(self, mock_backfill, mock_backfill_candles):
        mock_backfill.return_value = {"platform_id": 2, "markets": 12, "series": 4}
        mock_backfill_candles.return_value = {
            "platform_id": 2,
            "conditions": 3,
            "markets": 6,
            "candlesticks": 42,
        }

        conn = MagicMock()
        summary = backfill_with_candlesticks(
            conn,
            metadata_max_pages=5,
            candle_status="settled",
            missing_only=False,
            trade_limit=500,
            max_pages_per_condition=7,
        )

        mock_backfill.assert_called_once_with(conn, max_pages=5)
        mock_backfill_candles.assert_called_once_with(
            conn,
            status="settled",
            missing_only=False,
            trade_limit=500,
            max_pages_per_condition=7,
        )
        assert summary["platform_id"] == 2
        assert summary["markets"]["markets"] == 12
        assert summary["candlesticks"]["candlesticks"] == 42


def test_discover_fed_event_summaries_preserves_local_date_for_fomc_link():
    from datetime import date

    event = {
        "slug": "fed-decision-in-january",
        "title": "Fed decision in January?",
        "endDate": "2025-01-29T23:00:00-05:00",
        "markets": [],
    }
    with (
        patch.object(extractor, "discover_fed_events", return_value=[event]),
        patch.object(
            extractor,
            "get_fomc_meetings",
            return_value=[{"meeting_date": date(2025, 1, 29), "id": 77}],
        ),
    ):
        summaries = extractor.discover_fed_event_summaries(conn=MagicMock())

    assert len(summaries) == 1
    assert summaries[0]["close_date"] == date(2025, 1, 29)
    assert summaries[0]["suggested_fomc_meeting_id"] == 77
