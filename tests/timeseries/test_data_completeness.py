"""A day is complete once a settled request covered it, not because a row exists.

The Treasury dates below were checked against live LSEG daily history from 2016
to 2026: TYc1 has a bar on every session shared by the CME and NYSE calendars,
and no bar on the other CME holidays used here.
"""

from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock, Mock

import pandas as pd
import pytest

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries import cache as cache_module
from lseg_toolkit.timeseries.cache import CacheConfig, DataCache, FetchStatus
from lseg_toolkit.timeseries.calendars import _schedule
from lseg_toolkit.timeseries.enums import Granularity
from lseg_toolkit.timeseries.scheduler import jobs
from lseg_toolkit.timeseries.scheduler.config import SchedulerConfig
from lseg_toolkit.timeseries.scheduler.jobs import ExtractionJob
from lseg_toolkit.timeseries.storage.fetch_coverage import settled_through

from .conftest import _job_row, fetch_gap, run_instrument


def bars(days, price=100.0, column="close"):
    return pd.DataFrame(
        {column: [price] * len(days)}, index=pd.to_datetime(list(days), utc=True)
    )


@pytest.fixture
def store(monkeypatch):
    """A DataCache whose rows and coverage live in memory."""
    rows: dict[pd.Timestamp, float] = {}
    coverage: list[tuple[date, date]] = []

    @contextmanager
    def connection(*_args, **_kwargs):
        yield object()

    def save(_conn, _ident, frame, *_args, **_kwargs):
        rows.update(frame.iloc[:, 0].items())
        return len(frame)

    def load(*_args, **_kwargs):
        return pd.DataFrame(
            {"close": list(rows.values())}, index=pd.DatetimeIndex(list(rows))
        )

    monkeypatch.setattr(cache_module.storage, "get_connection", connection)
    monkeypatch.setattr(cache_module, "get_client", MagicMock)
    monkeypatch.setattr(cache_module, "get_registry", lambda: object())
    monkeypatch.setattr(
        cache_module,
        "get_instrument",
        lambda _conn, ric, **_kwargs: {"id": 1, "data_shape": "ohlcv", "lseg_ric": ric},
    )
    monkeypatch.setattr(cache_module, "load_timeseries", load)
    monkeypatch.setattr(cache_module, "save_timeseries", save)
    monkeypatch.setattr(
        cache_module, "load_fetch_coverage", lambda *_args: list(coverage)
    )
    monkeypatch.setattr(
        cache_module,
        "save_fetch_coverage",
        lambda _conn, _ident, _gran, start, end: (
            coverage.append((start, end)) if start <= end else None
        ),
    )
    cache = DataCache(
        CacheConfig(validate_instruments=False, auto_register_instruments=False)
    )
    cache.rows, cache.coverage = rows, coverage
    return cache


def provide(cache, monkeypatch, *frames):
    fetch = Mock(side_effect=frames)
    cache.client.get_history = fetch
    return fetch


def sessions(start, end):
    return _schedule("TYc1", start, end, Granularity.DAILY, None)


# --- Treasury calendar -------------------------------------------------------


@pytest.mark.parametrize(
    "holiday", [date(2025, 9, 1), date(2026, 1, 19), date(2025, 6, 19)]
)
def test_treasury_schedule_omits_cme_sessions_without_settlement(holiday):
    window = holiday - timedelta(days=4), holiday + timedelta(days=4)
    assert holiday not in set(sessions(*window).date)


@pytest.mark.parametrize("bond_holiday", [date(2025, 10, 13), date(2025, 11, 11)])
def test_treasury_schedule_keeps_days_futures_trade(bond_holiday):
    assert bond_holiday in set(sessions(bond_holiday, bond_holiday).date)


def test_range_spanning_labor_day_succeeds(store, monkeypatch):
    days = ["2025-08-28", "2025-08-29", "2025-09-02", "2025-09-03"]
    provide(store, monkeypatch, bars(days))
    result = store._get_or_fetch_single(
        "TYc1", "2025-08-28", "2025-09-03", Granularity.DAILY
    )
    assert result.success and result.coverage_verified
    assert result.total_rows == 4


# --- Cache planning ----------------------------------------------------------


def test_treasury_year_is_one_request_then_cached(store, monkeypatch):
    year = date(2024, 1, 1), date(2024, 12, 31)
    fetch = provide(store, monkeypatch, bars(sessions(*year)))
    assert len(store.get_or_fetch("TYc1", *year)) > 240
    store.get_or_fetch("TYc1", *year)
    fetch.assert_called_once()


def test_bar_stored_mid_session_is_replaced_once_the_day_closes(store, monkeypatch):
    # Coverage never includes the day of the request, so the partial 2026-01-06
    # bar has a row but no coverage.
    store.rows.update(bars(["2026-01-05", "2026-01-06"], 1.0).close.items())
    store.coverage.append((date(2026, 1, 5), date(2026, 1, 5)))
    fetch = provide(store, monkeypatch, bars(["2026-01-06"], 2.0))
    for _ in range(2):
        frame = store.get_or_fetch("TYc1", "2026-01-05", "2026-01-06")
        assert frame.close.tolist() == [1.0, 2.0]
    fetch.assert_called_once()
    # LSEG excludes the start date of a daily request.
    window = fetch.call_args.kwargs
    assert (window["start"], window["end"]) == ("2026-01-05", "2026-01-06")


def test_treasury_weekend_makes_no_request(store, monkeypatch):
    fetch = provide(store, monkeypatch)
    assert store.get_or_fetch("TYc1", "2026-01-10", "2026-01-11").empty
    fetch.assert_not_called()


# --- Missing bars ------------------------------------------------------------


def test_isolated_missing_bar_is_accepted_but_not_verified(store, monkeypatch):
    # LSEG has no USc1 bar for 2025-06-18; both neighbouring sessions exist.
    fetch = provide(
        store, monkeypatch, bars(["2025-06-16", "2025-06-17", "2025-06-20"])
    )
    first, again = (
        store._get_or_fetch_single(
            "USc1", "2025-06-16", "2025-06-20", Granularity.DAILY
        )
        for _ in range(2)
    )
    assert first.success and not first.coverage_verified
    assert again.status == FetchStatus.FROM_CACHE and not again.coverage_verified
    fetch.assert_called_once()


@pytest.mark.parametrize(
    "returned",
    [
        ["2026-01-05", "2026-01-08", "2026-01-09"],  # a run of two sessions
        ["2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"],  # truncated head
        ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"],  # truncated tail
    ],
)
def test_truncated_responses_still_fail_without_coverage(store, monkeypatch, returned):
    provide(store, monkeypatch, bars(returned))
    with pytest.raises(DataRetrievalError, match="coverage remains incomplete"):
        store.get_or_fetch("USc1", "2026-01-05", "2026-01-09")
    assert store.coverage == []


# --- Late publication --------------------------------------------------------

TUESDAY = date(2026, 12, 22)


@pytest.mark.parametrize(
    "end,last_row,expected",
    [
        # Monday's fixing is not out yet, so only Sunday and earlier are settled.
        ("2026-12-21", "2026-12-18", "2026-12-20"),
        ("2026-12-21", "2026-12-21", "2026-12-21"),
        # A silent weekend needs no further request.
        ("2026-12-20", "2026-12-18", "2026-12-20"),
        # Nothing at all came back for a recent range.
        ("2026-12-21", None, "2026-12-14"),
        # Old gaps are final.
        ("2026-12-04", "2026-12-01", "2026-12-04"),
    ],
)
def test_recent_weekdays_without_rows_are_not_settled(end, last_row, expected):
    index = pd.to_datetime([last_row] if last_row else [], utc=True)
    assert settled_through(
        date(2026, 11, 2), date.fromisoformat(end), index, today=TUESDAY
    ) == date.fromisoformat(expected)


def test_cache_asks_again_until_a_late_fixing_arrives(store, monkeypatch):
    today = datetime.now(UTC).date()
    last = today - timedelta(days=1)
    while last.weekday() > 4:
        last -= timedelta(days=1)
    before = last - timedelta(days=1)
    while before.weekday() > 4:
        before -= timedelta(days=1)
    fetch = provide(store, monkeypatch, bars([before]), bars([last]))
    assert len(store.get_or_fetch("CUSTOM", before, last)) == 1
    assert len(store.get_or_fetch("CUSTOM", before, last)) == 2
    assert len(store.get_or_fetch("CUSTOM", before, last)) == 2
    assert fetch.call_count == 2


# --- Scheduler ---------------------------------------------------------------


def test_scheduler_reconsiders_recent_days_after_success():
    today = datetime.now(UTC).date()
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    start, end = job._extraction_window(
        {"last_success_date": today}, 5, Granularity.DAILY
    )
    assert end == today
    assert start <= today - timedelta(days=5)


def test_scheduler_does_not_cover_an_unpublished_fixing(fx_spec, monkeypatch):
    today = datetime.now(UTC).date()
    saved = MagicMock()
    monkeypatch.setattr(jobs, "save_fetch_coverage", saved)
    monkeypatch.setattr(jobs, "save_timeseries", MagicMock(return_value=1))
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    old = today - timedelta(days=6)
    job.client.get_history.return_value = bars([old], column="BID")
    fetch_gap(job, MagicMock(), fx_spec, 7, old, today, Granularity.DAILY)
    # At least one weekday after `old` had no row and must stay open.
    assert saved.call_args.args[-1] < today - timedelta(days=1)


def test_repeated_failures_retry_daily_instead_of_pausing_forever(fx_spec, monkeypatch):
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    now = datetime.now(UTC)
    elapsed = {"consecutive_failures": 9, "next_retry_at": now - timedelta(hours=1)}
    waiting = {"consecutive_failures": 9, "next_retry_at": now + timedelta(hours=1)}
    assert job._extraction_window(elapsed, 5, Granularity.DAILY) is not None
    assert job._extraction_window(waiting, 5, Granularity.DAILY) is None

    monkeypatch.setattr(jobs, "get_instrument_states_batch", lambda *_a: {7: elapsed})
    monkeypatch.setattr(jobs, "detect_gaps", Mock(side_effect=RuntimeError("offline")))
    state = MagicMock()
    monkeypatch.setattr(jobs, "upsert_instrument_state", state)
    run_instrument(job, MagicMock(), fx_spec, 7, _job_row())
    # Under a day, so a daily job's next firing is not itself skipped.
    delay = state.call_args.kwargs["retry_delay_seconds"]
    assert timedelta(hours=12) <= timedelta(seconds=delay) < timedelta(days=1)
