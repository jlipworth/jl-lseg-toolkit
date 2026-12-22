"""Requests, waits and shutdown cost no more than the data needs."""

import os
import subprocess
import sys
import time
from datetime import date, timedelta
from unittest.mock import MagicMock

import pandas as pd
import pytest

from lseg_toolkit.exceptions import ProviderUnavailableError, SessionError
from lseg_toolkit.timeseries.client import ClientConfig, LSEGDataClient
from lseg_toolkit.timeseries.enums import Granularity
from lseg_toolkit.timeseries.fetch import (
    fetch_batch_history,
    fetch_grouped_history,
    fetch_timeseries,
)
from lseg_toolkit.timeseries.scheduler.config import SchedulerConfig
from lseg_toolkit.timeseries.scheduler.jobs import DateGap, ExtractionJob, _Plan

FIRST, LAST = date(2026, 1, 5), date(2026, 1, 9)


def test_process_exits_promptly_with_an_open_pool():
    """Python 3.13 waited about 20 seconds for the pool's worker threads."""
    script = (
        "from lseg_toolkit.timeseries.config import DatabaseConfig\n"
        "from lseg_toolkit.timeseries.storage.connection import get_pool\n"
        "get_pool(DatabaseConfig(host='127.0.0.1', port=1))\n"
        "print('ready', flush=True)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env=os.environ,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline() == "ready\n"
        started = time.monotonic()
        process.wait(timeout=30)
        assert time.monotonic() - started < 5
    finally:
        process.kill()
        process.stdout.close()


# --- Provider outages --------------------------------------------------------


def test_scheduler_request_retries_do_not_wait_for_the_job_retry_delay():
    config = SchedulerConfig(retry_base_delay=60, request_retry_delay=2.5)
    assert config.client_config().retry_delay == 2.5
    assert SchedulerConfig().client_config().retry_delay < 60


def test_request_retry_delay_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("SCHEDULER_REQUEST_RETRY_DELAY", "1.5")
    assert SchedulerConfig.from_env().request_retry_delay == 1.5
    with pytest.raises(ValueError, match="request_retry_delay"):
        SchedulerConfig(request_retry_delay=-1)


def test_exhausted_retries_are_reported_as_an_outage():
    client = LSEGDataClient(ClientConfig(max_retries=2, retry_delay=0))
    with pytest.raises(ProviderUnavailableError):
        client._retry_with_backoff(MagicMock(side_effect=OSError("down")), "fetch")
    with pytest.raises(Exception, match="Permanent") as caught:
        client._retry_with_backoff(MagicMock(side_effect=TypeError("bad")), "fetch")
    assert not isinstance(caught.value, ProviderUnavailableError)


@pytest.mark.parametrize(
    "error,calls",
    [(SessionError("logged out"), 1), (ProviderUnavailableError("down"), 3)],
)
def test_outage_is_not_repeated_for_every_ric(error, calls):
    rics = [f"R{i}=" for i in range(40)]
    client = MagicMock()
    client.get_history.side_effect = error
    results = fetch_batch_history(client, rics, FIRST, LAST, Granularity.DAILY)
    assert client.get_history.call_count == calls
    assert list(results) == rics
    assert all(result is error for result in results.values())

    client.get_history.reset_mock()
    with pytest.raises(type(error)):
        fetch_timeseries(rics, FIRST, LAST, client=client)
    assert client.get_history.call_count == calls


def test_outage_stops_later_date_ranges():
    client = MagicMock()
    client.get_history.side_effect = SessionError("logged out")
    requests = [
        (ric, ric, FIRST - timedelta(days=i), LAST)
        for i in range(10)
        for ric in ("A=", "B=")
    ]
    results = list(
        fetch_grouped_history(
            client, requests, Granularity.DAILY, fetch_one=MagicMock()
        )
    )
    assert client.get_history.call_count == 1
    assert len(results) == len(requests)
    assert all(isinstance(result[3], SessionError) for result in results)


def test_failures_of_single_rics_still_leave_the_others():
    def history(rics, **_kwargs):
        if not isinstance(rics, str) or rics in ("A=", "C="):
            raise ProviderUnavailableError(f"cannot fetch {rics}")
        return pd.DataFrame({"BID": [1.0]}, index=pd.to_datetime([FIRST]))

    client = MagicMock()
    client.get_history.side_effect = history
    results = fetch_batch_history(
        client, ["A=", "B=", "C=", "D="], FIRST, LAST, Granularity.DAILY
    )
    assert {ric: isinstance(r, Exception) for ric, r in results.items()} == {
        "A=": True,
        "B=": False,
        "C=": True,
        "D=": False,
    }


# --- Chunking ----------------------------------------------------------------


@pytest.mark.parametrize(
    "granularity,requests",
    [
        (Granularity.DAILY, 1),
        (Granularity.WEEKLY, 1),
        (Granularity.HOURLY, 5),
    ],
)
def test_only_intraday_backfills_are_chunked(fx_spec, granularity, requests):
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    fetched = []

    def fetch(_spec, first, last, _granularity):
        fetched.append((first, last))
        return pd.DataFrame()

    job._fetch_timeseries = fetch
    start = date(2025, 1, 1)
    plan = _Plan(fx_spec, 7, gaps=[DateGap(start, date(2025, 12, 31))])
    job._fetch_plans([plan], granularity, 90)
    assert len(fetched) == requests
    assert fetched[0][0] == start
    assert fetched[-1][1] == date(2025, 12, 31)
