"""lseg-extract requests only ranges that no settled request has covered."""

from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries import pipeline as module
from lseg_toolkit.timeseries.cli import _build_config, create_parser
from lseg_toolkit.timeseries.config import TimeSeriesConfig
from lseg_toolkit.timeseries.enums import AssetClass, Granularity
from lseg_toolkit.timeseries.pipeline import TimeSeriesExtractionPipeline

START, END = date(2026, 1, 5), date(2026, 1, 30)
TODAY = datetime.now(UTC).date()


class Provider:
    """A client that returns weekday quotes for whatever dates are asked."""

    def __init__(self):
        self.requests = []
        self.fail = set()
        self.empty = False
        self.missing = set()

    def get_history(self, rics, start, end, fields=None, interval="daily", **_kw):
        names = [rics] if isinstance(rics, str) else rics
        first, last = pd.Timestamp(start), pd.Timestamp(end)
        self.requests.append((tuple(names), first.date(), last.date()))
        if self.fail & set(names):
            raise DataRetrievalError("provider failure")
        # LSEG excludes the start date of a daily request.
        days = pd.bdate_range(first + timedelta(days=1), last)
        days = days[[day.date() not in self.missing for day in days]]
        if self.empty or not len(days):
            return pd.DataFrame()
        columns = {
            (ric, name): [1.0] * len(days) for ric in names for name in ("BID", "ASK")
        }
        frame = pd.DataFrame(columns, index=days)
        return frame if len(names) > 1 else frame.droplevel(0, axis=1)

    def close(self):
        pass


@pytest.fixture
def world(monkeypatch):
    """The provider plus in-memory instruments, observations and coverage."""
    state = SimpleNamespace(
        provider=Provider(), instruments={}, rows={}, coverage={}, logged=[]
    )

    @contextmanager
    def connection(*_args, **_kwargs):
        yield object()

    def save_instrument(_conn, symbol, **_kwargs):
        return state.instruments.setdefault(symbol, len(state.instruments) + 1)

    def save_timeseries(_conn, ident, frame, *_args, **_kwargs):
        state.rows.setdefault(ident, set()).update(frame.index)
        return len(frame)

    def save_coverage(_conn, ident, _granularity, first, last):
        if first <= last:
            state.coverage.setdefault(ident, []).append((first, last))

    def get_instrument(_conn, symbol):
        ident = state.instruments.get(symbol)
        return {"id": ident} if ident else None

    for name, value in {
        "get_connection": connection,
        "get_client": lambda: state.provider,
        "get_instrument": get_instrument,
        "save_instrument": save_instrument,
        "save_timeseries": save_timeseries,
        "save_fetch_coverage": save_coverage,
        "load_fetch_coverage": lambda _c, ident, *_a: state.coverage.get(ident, []),
        "load_timestamps": lambda *_a, instrument_id, **_k: pd.DatetimeIndex(
            sorted(state.rows.get(instrument_id, ()))
        ),
        "log_extraction": lambda _conn, *args: state.logged.append(args),
    }.items():
        monkeypatch.setattr(module, name, value)
    return state


def extract(*symbols, start=START, end=END, asset_class=AssetClass.FX_SPOT, **options):
    config = TimeSeriesConfig(
        symbols=list(symbols),
        asset_class=asset_class,
        start_date=start,
        end_date=end,
        export_parquet=False,
        **options,
    )
    return TimeSeriesExtractionPipeline(config, verbose=False).run().results


def test_second_run_requests_nothing(world):
    first = extract("EURUSD", "USDJPY")
    assert all(result.success and result.rows_fetched == 20 for result in first)
    assert len(world.provider.requests) == 1

    second = extract("EURUSD", "USDJPY")
    assert len(world.provider.requests) == 1
    assert [(r.success, r.rows_fetched) for r in second] == [(True, 0), (True, 0)]
    assert all(result.up_to_date for result in second)
    assert not any(result.up_to_date for result in first)


def test_refresh_requests_the_whole_range_again(world):
    extract("EURUSD")
    result = extract("EURUSD", refresh=True)[0]
    assert result.rows_fetched == 20
    assert world.provider.requests[0] == world.provider.requests[1]


def test_only_missing_ranges_are_requested(world):
    extract("EURUSD", start=date(2026, 1, 12), end=date(2026, 1, 16))
    world.provider.requests.clear()
    result = extract("EURUSD")[0]
    # Daily requests start one day early because LSEG excludes the start date.
    assert world.provider.requests == [
        (("EUR=",), date(2026, 1, 4), date(2026, 1, 11)),
        (("EUR=",), date(2026, 1, 16), END),
    ]
    assert result.rows_fetched == 15
    assert (result.start_date, result.end_date) == (START, END)


def test_new_symbol_does_not_repeat_stored_ones(world):
    extract("EURUSD")
    world.provider.requests.clear()
    results = extract("EURUSD", "USDJPY")
    assert [names for names, *_ in world.provider.requests] == [("JPY=",)]
    assert [result.rows_fetched for result in results] == [0, 20]


def test_today_is_requested_again(world):
    start = TODAY - timedelta(days=30)
    extract("EURUSD", start=start, end=TODAY)
    world.provider.requests.clear()
    assert extract("EURUSD", start=start, end=TODAY)[0].success
    ((_, first, last),) = world.provider.requests
    assert last == TODAY
    assert first > TODAY - timedelta(days=10)


def test_quiet_tail_after_stored_history_is_not_a_failure(world):
    start = TODAY - timedelta(days=30)
    extract("EURUSD", start=start, end=TODAY)
    world.provider.empty = True
    result = extract("EURUSD", start=start, end=TODAY)[0]
    assert result.success and result.rows_fetched == 0


def test_failed_request_is_reported_and_not_marked_as_stored(world):
    world.provider.fail = {"JPY="}
    results = extract("EURUSD", "USDJPY")
    assert [result.success for result in results] == [True, False]
    assert "provider failure" in results[1].error
    world.provider.fail = set()
    world.provider.requests.clear()
    assert extract("EURUSD", "USDJPY")[1].rows_fetched == 20
    assert [names for names, *_ in world.provider.requests] == [("JPY=",)]


def test_unknown_history_stays_a_failure_and_is_asked_again(world):
    world.provider.empty = True
    assert extract("EURUSD")[0].error == "No data returned"
    assert not world.coverage
    world.provider.empty = False
    assert extract("EURUSD")[0].rows_fetched == 20


def test_missing_treasury_sessions_are_stored_but_asked_again(world):
    world.provider.missing = {date(2026, 1, 13), date(2026, 1, 14)}
    options = {"asset_class": AssetClass.BOND_FUTURES}
    with patch.object(Provider, "get_history", _as_prices(Provider.get_history)):
        assert extract("ZN", **options)[0].success
        assert not world.coverage
        world.provider.missing = set()
        extract("ZN", **options)
        assert world.coverage
        world.provider.requests.clear()
        assert extract("ZN", **options)[0].up_to_date
    assert not world.provider.requests


def _as_prices(history):
    def get_history(*args, **kwargs):
        frame = history(*args, **kwargs)
        return frame.rename(columns={"BID": "TRDPRC_1", "ASK": "OPEN_PRC"})

    return get_history


def test_unreachable_database_fails_before_any_request(world, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise ConnectionError("database is down")

    monkeypatch.setattr(module, "get_connection", refuse)
    results = extract("EURUSD", "USDJPY")
    assert [result.error for result in results] == ["database is down"] * 2
    assert not world.provider.requests


def test_log_records_the_range_that_was_requested(world):
    extract("EURUSD", end=date(2026, 1, 16))
    extract("EURUSD")
    extract("EURUSD")
    assert [entry[1:3] for entry in world.logged] == [
        (START, date(2026, 1, 16)),
        (date(2026, 1, 17), END),
    ]


@pytest.mark.parametrize("arguments,refresh", [([], False), (["--refresh"], True)])
def test_refresh_flag(arguments, refresh):
    parser = create_parser()
    args = parser.parse_args(["ZN", *arguments])
    config = _build_config(parser, args)
    assert config.refresh is refresh
    assert config.to_dict()["refresh"] is refresh
    assert config.granularity == Granularity.DAILY
