"""Offline scheduler regressions for timezone and failed SQL transactions."""

from contextlib import contextmanager
from datetime import UTC, date, datetime
from unittest.mock import MagicMock

import pandas as pd
import psycopg
import pytest
from apscheduler.schedulers.background import BackgroundScheduler

from lseg_toolkit.timeseries.enums import AssetClass, DataShape, Granularity
from lseg_toolkit.timeseries.scheduler import jobs
from lseg_toolkit.timeseries.scheduler.config import SchedulerConfig
from lseg_toolkit.timeseries.scheduler.daemon import ExtractionDaemon
from lseg_toolkit.timeseries.scheduler.jobs import ExtractionJob
from lseg_toolkit.timeseries.scheduler.models import InstrumentSpec


@pytest.mark.parametrize("month,expected_hour", [(1, 23), (7, 22)])
def test_cron_uses_scheduler_timezone_not_host_timezone(month, expected_hour):
    daemon = ExtractionDaemon()
    daemon.scheduler = BackgroundScheduler(timezone="America/New_York")
    daemon._schedule_job({"id": 1, "name": "daily", "schedule_cron": "30 18 * * *"})
    trigger = daemon.scheduler.get_job("job_1").trigger
    now = datetime(2026, month, 15, tzinfo=UTC)
    next_fire = trigger.get_next_fire_time(None, now)
    assert next_fire.astimezone(UTC).hour == expected_hour
    assert next_fire.minute == 30


def test_environment_default_retention_matches_dataclass(monkeypatch):
    monkeypatch.delenv("SCHEDULER_INTRADAY_RETENTION", raising=False)
    assert (
        SchedulerConfig.from_env().intraday_retention_days
        == SchedulerConfig().intraday_retention_days
    )


def test_database_error_rolls_back_before_recording_instrument_failure(monkeypatch):
    conn = MagicMock()
    events = []

    @contextmanager
    def transaction():
        events.append("begin")
        try:
            yield
        except Exception:
            events.append("rollback")
            raise

    conn.transaction = transaction
    monkeypatch.setattr(jobs, "get_instrument_state", lambda *_a: None)

    def fail_sql(*_args, **_kwargs):
        raise psycopg.DatabaseError("synthetic database failure")

    monkeypatch.setattr(jobs, "detect_gaps", fail_sql)

    def record_state(*_args, **kwargs):
        assert events[-1] == "rollback"
        assert not kwargs["success"]
        events.append("failure recorded")

    monkeypatch.setattr(jobs, "upsert_instrument_state", record_state)
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    spec = InstrumentSpec("EURUSD", "EUR=", AssetClass.FX_SPOT, DataShape.QUOTE)
    result = job._extract_instrument(
        conn,
        spec,
        1,
        {"granularity": "daily", "lookback_days": 5, "max_chunk_days": 30},
    )
    assert not result.success
    assert events == ["begin", "rollback", "failure recorded"]


@pytest.mark.parametrize("chunk_days", [0, -1])
def test_nonpositive_chunk_size_fails_without_fetching(chunk_days):
    client = MagicMock()
    job = ExtractionJob(1, client, SchedulerConfig())
    spec = InstrumentSpec("EURUSD", "EUR=", AssetClass.FX_SPOT, DataShape.QUOTE)
    with pytest.raises(ValueError, match="max_chunk_days"):
        job._fetch_gap(
            MagicMock(),
            spec,
            1,
            date(2026, 1, 1),
            date(2026, 1, 2),
            Granularity.DAILY,
            chunk_days,
        )
    client.get_history.assert_not_called()


def test_default_daily_jobs_skip_weekends_and_include_monday():
    from apscheduler.triggers.cron import CronTrigger

    from lseg_toolkit.timeseries.scheduler.default_jobs import (
        FF_STRIP_JOB_SPECS,
        RATE_DECISION_JOB_SPECS,
    )

    for spec in [FF_STRIP_JOB_SPECS[0], *RATE_DECISION_JOB_SPECS]:
        trigger = CronTrigger.from_crontab(
            spec.schedule_cron, timezone="America/New_York"
        )
        # After every Friday firing (including 22:00 New York).
        after_friday = datetime(2026, 9, 12, 4, tzinfo=UTC)
        next_fire = trigger.get_next_fire_time(None, after_friday)
        assert next_fire.weekday() == 0


def test_default_ff_hourly_includes_sunday_not_saturday():
    from apscheduler.triggers.cron import CronTrigger

    from lseg_toolkit.timeseries.scheduler.default_jobs import FF_STRIP_JOB_SPECS

    trigger = CronTrigger.from_crontab(
        FF_STRIP_JOB_SPECS[1].schedule_cron, timezone="America/New_York"
    )
    saturday = datetime(2026, 9, 12, 4, tzinfo=UTC)
    assert trigger.get_next_fire_time(None, saturday).weekday() == 6


def test_successful_empty_scheduler_chunks_record_coverage(monkeypatch):
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    spec = InstrumentSpec("EURUSD", "EUR=", AssetClass.FX_SPOT, DataShape.QUOTE)
    monkeypatch.setattr(job, "_fetch_timeseries", lambda *_args: pd.DataFrame())
    coverage = MagicMock()
    monkeypatch.setattr(jobs, "save_fetch_coverage", coverage)
    job._fetch_gap(
        MagicMock(), spec, 7, date(2026, 1, 1), date(2026, 1, 3), Granularity.HOURLY, 2
    )
    assert [call.args[-2:] for call in coverage.call_args_list] == [
        (date(2026, 1, 1), date(2026, 1, 2)),
        (date(2026, 1, 3), date(2026, 1, 3)),
    ]


def test_failed_scheduler_chunk_does_not_record_coverage(monkeypatch):
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    spec = InstrumentSpec("EURUSD", "EUR=", AssetClass.FX_SPOT, DataShape.QUOTE)
    monkeypatch.setattr(
        job, "_fetch_timeseries", MagicMock(side_effect=RuntimeError("provider failed"))
    )
    coverage = MagicMock()
    monkeypatch.setattr(jobs, "save_fetch_coverage", coverage)
    with pytest.raises(RuntimeError, match="provider failed"):
        job._fetch_gap(
            MagicMock(),
            spec,
            7,
            date(2026, 1, 1),
            date(2026, 1, 3),
            Granularity.HOURLY,
            2,
        )
    coverage.assert_not_called()


def test_none_scheduler_response_is_a_failure_without_coverage(monkeypatch):
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    spec = InstrumentSpec("EURUSD", "EUR=", AssetClass.FX_SPOT, DataShape.QUOTE)
    monkeypatch.setattr(job, "_fetch_timeseries", lambda *_args: None)
    coverage = MagicMock()
    monkeypatch.setattr(jobs, "save_fetch_coverage", coverage)
    with pytest.raises(ValueError, match="No provider response"):
        job._fetch_gap(
            MagicMock(),
            spec,
            7,
            date(2026, 1, 5),
            date(2026, 1, 7),
            Granularity.DAILY,
            30,
        )
    coverage.assert_not_called()


def test_incomplete_scheduler_coverage_does_not_advance_watermark(monkeypatch):
    from lseg_toolkit.timeseries.cache import DateGap

    conn = MagicMock()
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    spec = InstrumentSpec("ZN", "TYc1", AssetClass.BOND_FUTURES, DataShape.OHLCV)
    monkeypatch.setattr(jobs, "get_instrument_state", lambda *_args: None)
    gap = DateGap(date(2026, 1, 5), date(2026, 1, 7))
    detector = MagicMock(return_value=[gap])
    monkeypatch.setattr(jobs, "detect_gaps", detector)
    monkeypatch.setattr(job, "_fetch_timeseries", lambda *_a: pd.DataFrame())
    state = MagicMock()
    monkeypatch.setattr(jobs, "upsert_instrument_state", state)
    result = job._extract_instrument(
        conn,
        spec,
        7,
        {"granularity": "daily", "lookback_days": 5, "max_chunk_days": 30},
    )
    assert not result.success
    assert "coverage remains incomplete" in result.error
    assert state.call_args.kwargs["success"] is False
    assert "last_date" not in state.call_args.kwargs
    assert detector.call_args.kwargs["refresh_mutable"] is False


def _job_row(**overrides):
    return {
        "id": 1,
        "name": "daily",
        "enabled": True,
        "schedule_cron": "0 18 * * mon-fri",
        "instrument_group": "benchmark_fixings",
        "granularity": "daily",
        "lookback_days": 5,
        "max_chunk_days": 30,
        **overrides,
    }


@pytest.mark.parametrize(
    "group,interval",
    [("fx_spot", "daily"), ("stir_ff", "daily"), ("stir_ff", "hourly")],
)
def test_sdk_none_fails_without_coverage_or_watermark(monkeypatch, group, interval):
    from lseg_toolkit.timeseries import client
    from lseg_toolkit.timeseries.scheduler.universes import build_universe

    sdk = MagicMock(return_value=None)
    monkeypatch.setattr(client.rd, "get_history", sdk)
    monkeypatch.setattr(client, "SessionManager", MagicMock())
    monkeypatch.setattr(jobs, "get_instrument_state", lambda *_args: None)
    coverage, state = MagicMock(), MagicMock()
    monkeypatch.setattr(jobs, "save_fetch_coverage", coverage)
    monkeypatch.setattr(jobs, "upsert_instrument_state", state)
    spec = build_universe(group)[0]
    config = SchedulerConfig(max_retries=1, rate_limit_delay=0)
    with client.LSEGDataClient(config.client_config()) as real_client:
        job = ExtractionJob(1, real_client, config)
        result = job._extract_instrument(
            MagicMock(), spec, 7, _job_row(instrument_group=group, granularity=interval)
        )
    sdk.assert_called_once()
    assert not result.success
    assert "returned None" in result.error
    coverage.assert_not_called()
    state.assert_called_once()
    assert not state.call_args.kwargs["success"]
    assert "last_date" not in state.call_args.kwargs


def test_legacy_history_signature_still_works():
    client = MagicMock()

    def legacy_history(rics, start, end, interval):
        assert (rics, start, end, interval) == (
            "EUR=",
            "2025-12-31",
            "2026-01-01",
            "daily",
        )
        return pd.DataFrame()

    client.get_history.side_effect = legacy_history
    job = ExtractionJob(1, client, SchedulerConfig())
    spec = InstrumentSpec("EURUSD", "EUR=", AssetClass.FX_SPOT, DataShape.QUOTE)
    day = date(2026, 1, 1)
    assert job._fetch_timeseries(spec, day, day, Granularity.DAILY).empty
    client.get_history.assert_called_once()


@pytest.fixture
def mocked_run(monkeypatch):
    conn = MagicMock()
    job = ExtractionJob(
        1, MagicMock(), SchedulerConfig(consecutive_failure_threshold=3)
    )
    row = _job_row()
    monkeypatch.setattr(jobs, "get_job_by_id", MagicMock(return_value=row))
    monkeypatch.setattr(
        job, "_ensure_instruments", MagicMock(return_value=[1, 2, 3, 4])
    )
    monkeypatch.setattr(jobs, "create_run", MagicMock(return_value=42))
    monkeypatch.setattr(jobs, "complete_run", MagicMock())
    monkeypatch.setattr(jobs, "get_instrument_states_batch", MagicMock(return_value={}))
    monkeypatch.setattr(jobs, "detect_gaps", MagicMock(return_value=[]))
    monkeypatch.setattr(jobs, "upsert_instrument_state", MagicMock())
    return conn, job, row


def test_disabled_after_scheduling_requires_explicit_manual_run(mocked_run):
    conn, job, row = mocked_run
    row["enabled"] = False
    assert job.execute(conn).status == "skipped"
    jobs.create_run.assert_not_called()
    job._ensure_instruments.assert_not_called()
    assert job.execute(conn, manual=True).instruments_success == 4
    jobs.create_run.assert_called_once()


@pytest.mark.parametrize(
    "error,status",
    [(RuntimeError("broken"), "failed"), (KeyboardInterrupt(), "interrupted")],
)
def test_exception_rolls_back_and_finalizes_run(mocked_run, monkeypatch, error, status):
    conn, job, _ = mocked_run
    monkeypatch.setattr(job, "_extract_instrument", MagicMock(side_effect=error))
    with pytest.raises(type(error)):
        job.execute(conn)
    conn.rollback.assert_called_once()
    jobs.complete_run.assert_called_once()
    assert jobs.complete_run.call_args.args == (conn, 42, status)
    assert type(error).__name__ in jobs.complete_run.call_args.kwargs["error_summary"]
    assert "pg_advisory_lock" in conn.execute.call_args_list[0].args[0]
    assert "pg_advisory_unlock" in conn.execute.call_args_list[-1].args[0]
    assert conn.commit.call_count >= 2


def test_backoff_and_failure_pause_do_not_touch_state(mocked_run):
    from datetime import timedelta

    conn, job, _ = mocked_run
    now = datetime.now(UTC)
    jobs.get_instrument_states_batch.return_value = {
        1: {"next_retry_at": now + timedelta(hours=1), "consecutive_failures": 1},
        2: {"next_retry_at": now - timedelta(hours=1), "consecutive_failures": 3},
        3: {"next_retry_at": now - timedelta(hours=1), "consecutive_failures": 2},
    }
    result = job.execute(conn)
    assert (
        result.instruments_success,
        result.instruments_failed,
        result.instruments_skipped,
    ) == (2, 0, 2)
    assert result.status == "partial"
    assert jobs.detect_gaps.call_count == 2
    assert [call.args[2] for call in jobs.upsert_instrument_state.call_args_list] == [
        3,
        4,
    ]
    assert "2 skipped" in jobs.complete_run.call_args.kwargs["error_summary"]


def test_utc_retry_and_capped_exponential_delay(monkeypatch):
    from datetime import timedelta

    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    monkeypatch.setattr(
        jobs, "get_instrument_state", lambda *_args: {"consecutive_failures": 2}
    )
    monkeypatch.setattr(
        jobs, "detect_gaps", MagicMock(side_effect=RuntimeError("offline"))
    )
    spec = InstrumentSpec("EURUSD", "EUR=", AssetClass.FX_SPOT, DataShape.QUOTE)
    job = ExtractionJob(
        1, MagicMock(), SchedulerConfig(retry_base_delay=60, retry_max_delay=200)
    )
    assert not job._extract_instrument(conn, spec, 7, _job_row()).success
    _, _, attempted, retry, _ = cur.execute.call_args.args[1]
    assert attempted.tzinfo is UTC and retry.tzinfo is UTC
    assert retry - attempted == timedelta(seconds=200)


@pytest.mark.parametrize("interval", ["10min", "30min"])
def test_intraday_retention_is_utc_and_reads_coverage_by_id(monkeypatch, interval):
    from datetime import timedelta

    conn = MagicMock()
    job = ExtractionJob(1, MagicMock(), SchedulerConfig(intraday_retention_days=10))
    spec = InstrumentSpec("EURUSD", "EUR=", AssetClass.FX_SPOT, DataShape.QUOTE)
    monkeypatch.setattr(jobs, "get_instrument_state", lambda *_args: None)
    monkeypatch.setattr(jobs, "upsert_instrument_state", MagicMock())
    coverage = MagicMock(return_value=[])
    monkeypatch.setattr(jobs, "load_fetch_coverage", coverage)
    monkeypatch.setattr(job, "_fetch_timeseries", lambda *_a: pd.DataFrame())
    result = job._extract_instrument(
        conn, spec, 7, _job_row(granularity=interval, lookback_days=365)
    )
    assert not result.success
    assert coverage.call_count == 2
    today = datetime.now(UTC).date()
    for call in coverage.call_args_list:
        assert call.args == (
            conn,
            7,
            Granularity(interval),
            today - timedelta(days=10),
            today,
        )
    conn.cursor.assert_not_called()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"instrument_group": "missing"},
        {"instrument_group": "benchmark_fixings", "granularity": "hourly"},
        {"instrument_group": "euribor_fixings", "granularity": "weekly"},
        {"instrument_group": "stir_ff", "granularity": "30min"},
        {"instrument_group": "stir_futures", "granularity": "weekly"},
        {"instrument_group": "fx_spot", "granularity": "tick"},
        {"lookback_days": 0},
        {"max_chunk_days": -1},
        {"priority": 101},
        {"schedule_cron": "bad"},
    ],
)
def test_creation_and_execution_share_job_validation(mocked_run, kwargs):
    from lseg_toolkit.timeseries.scheduler.state import create_job

    conn, job, row = mocked_run
    row.update(kwargs)
    with pytest.raises(ValueError):
        create_job(conn, **{k: v for k, v in row.items() if k != "id"})
    conn.cursor.assert_not_called()
    with pytest.raises(ValueError):
        job.execute(conn)
    jobs.create_run.assert_not_called()


def test_rejects_nonpositive_limits():
    from lseg_toolkit.timeseries.scheduler.state import get_recent_runs

    with pytest.raises(ValueError, match="limit"):
        get_recent_runs(MagicMock(), limit=0)
    for setting in (
        "max_workers",
        "default_max_chunk_days",
        "max_rics_per_batch",
        "consecutive_failure_threshold",
    ):
        with pytest.raises(ValueError, match=setting):
            SchedulerConfig(**{setting: 0})


def test_cleanup_skips_recent_or_owned_runs():
    from lseg_toolkit.timeseries.scheduler.state import interrupt_stale_runs

    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.rowcount = 2
    assert interrupt_stale_runs(conn) == 2
    sql = cur.execute.call_args.args[0]
    assert "started_at < NOW() - INTERVAL" in sql
    assert "pg_try_advisory_xact_lock" in sql


def test_daemon_uses_configured_client_and_joins_idle_health_thread(monkeypatch):
    from lseg_toolkit.timeseries.scheduler import daemon

    monkeypatch.setattr(daemon, "init_db", MagicMock())
    monkeypatch.setattr(daemon.signal, "signal", MagicMock())
    config = SchedulerConfig(
        max_retries=2, retry_base_delay=7, rate_limit_delay=0.2, max_rics_per_batch=42
    )
    worker = ExtractionDaemon(config)
    monkeypatch.setattr(worker, "_cleanup_zombie_runs", MagicMock())
    worker.setup()
    assert worker.client.config.max_retries == 2
    assert worker.client.config.retry_delay == 7
    assert worker.client.config.rate_limit_delay == 0.2
    assert worker.client.config.max_rics_per_request == 42
    client = MagicMock()
    worker.client = client
    worker._start_health_check()
    thread = worker._health_check_thread
    assert thread.is_alive()
    worker.stop()
    worker.stop()
    assert not thread.is_alive()
    client.close.assert_called_once()
    client.get_data.assert_not_called()


def test_health_check_reconnect_and_shutdown_use_shared_session_lock(monkeypatch):
    from lseg_toolkit.client import session
    from lseg_toolkit.timeseries.client import LSEGDataClient

    events = []

    def record(event):
        events.append((event, session.SESSION_LOCK._is_owned()))

    def probe(**_kwargs):
        record("probe")
        if len(events) == 2:
            raise RuntimeError("lost session")
        return pd.DataFrame({"DSPLY_NAME": ["EUR"]})

    monkeypatch.setattr(session, "_session_users", 0)
    monkeypatch.setattr(session, "load_app_key", lambda: None)
    monkeypatch.setattr(session.rd, "open_session", lambda: record("open"))
    monkeypatch.setattr(session.rd, "close_session", lambda: record("close"))
    monkeypatch.setattr(session.rd, "get_data", probe)
    worker = ExtractionDaemon(SchedulerConfig(max_retries=1, rate_limit_delay=0))
    worker.client = LSEGDataClient(worker.config.client_config())
    try:
        worker._check_session()
    finally:
        worker.stop()
    worker._check_session()
    assert events == [(event, True) for event in ("open", "probe", "close") * 2]
    assert session._session_users == 0


def test_shutdown_during_probe_prevents_reconnect_and_waits_before_close():
    import threading

    worker = ExtractionDaemon()
    client = MagicMock()
    worker.client = client
    probing, finish = threading.Event(), threading.Event()

    def probe(*_args, **_kwargs):
        probing.set()
        finish.wait(timeout=3)
        raise RuntimeError("disconnected")

    client.get_data.side_effect = probe
    health = threading.Thread(target=worker._check_session)
    worker._health_check_thread = health
    health.start()
    assert probing.wait(timeout=2)
    stopper = threading.Thread(target=worker.stop)
    stopper.start()
    try:
        assert worker._shutdown.wait(timeout=2)
        client.close.assert_not_called()
    finally:
        finish.set()
        stopper.join(timeout=2)
    assert not health.is_alive() and not stopper.is_alive()
    client.get_data.assert_called_once()
    client.close.assert_called_once()


def test_known_calendar_reloads_timestamps_by_id_before_watermark(monkeypatch):
    from lseg_toolkit.timeseries import cache

    conn = MagicMock()
    spec = InstrumentSpec("ZN", "TYc1", AssetClass.BOND_FUTURES, DataShape.OHLCV)
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    expected = pd.date_range(end=datetime.now(UTC).date(), periods=3, tz="UTC")
    read = MagicMock(side_effect=[expected[:0], expected[:-1]])
    monkeypatch.setattr(jobs, "_schedule", lambda *_a: expected)
    monkeypatch.setattr(jobs, "load_timestamps", read)
    monkeypatch.setattr(jobs, "get_instrument_state", lambda *_a: None)
    monkeypatch.setattr(jobs, "upsert_instrument_state", MagicMock())
    monkeypatch.setattr(job, "_fetch_timeseries", lambda *_a: pd.DataFrame())
    monkeypatch.setattr(
        cache, "get_instrument_id", MagicMock(side_effect=AssertionError)
    )
    assert job._extract_instrument(conn, spec, 7, _job_row()).success
    assert read.call_count == 2
    for call in read.call_args_list:
        assert call.kwargs == {"instrument_id": 7, "data_shape": DataShape.OHLCV}
    cache.get_instrument_id.assert_not_called()
    assert jobs.upsert_instrument_state.call_args.kwargs["success"]


@pytest.mark.parametrize("command,enabled", [("enable", True), ("disable", False)])
def test_cli_dispatches_toggle(monkeypatch, command, enabled):
    from lseg_toolkit.timeseries.scheduler import cli

    connection = MagicMock()
    monkeypatch.setattr(cli, "get_connection", connection)
    monkeypatch.setattr(cli, "get_job_by_name", MagicMock(return_value=_job_row()))
    monkeypatch.setattr(cli, "update_job_enabled", MagicMock())
    monkeypatch.setattr(cli.sys, "argv", ["lseg-scheduler", command, "daily"])
    assert cli.main() == 0
    conn = connection.return_value.__enter__.return_value
    cli.update_job_enabled.assert_called_once_with(conn, 1, enabled)
    connection.return_value.__exit__.assert_called_once_with(None, None, None)
    conn.commit.assert_not_called()


def test_scheduler_wide_singleton_rejects_unknown_fields_before_coverage(monkeypatch):
    from lseg_toolkit.exceptions import DataRetrievalError

    client = MagicMock()
    job = ExtractionJob(1, client, SchedulerConfig())
    spec = InstrumentSpec("ES", "ESc1", AssetClass.INDEX_FUTURES, DataShape.OHLCV)
    day = date(2025, 1, 2)
    save, coverage = MagicMock(return_value=1), MagicMock()
    monkeypatch.setattr(jobs, "save_timeseries", save)
    monkeypatch.setattr(jobs, "save_fetch_coverage", coverage)
    args = (MagicMock(), spec, 7, day, day, Granularity.DAILY, 1)
    client.get_history.return_value = pd.DataFrame(
        {("ESc1", "UNKNOWN"): [1]}, index=[day]
    )
    with pytest.raises(DataRetrievalError, match="No writable"):
        job._fetch_gap(*args)
    save.assert_not_called()
    coverage.assert_not_called()
    client.get_history.return_value = pd.DataFrame(
        {("ESc1", "TRDPRC_1"): [5040.0]}, index=[day]
    )
    assert job._fetch_gap(*args) == 1
    assert save.call_args.args[2].close.tolist() == [5040.0]
    coverage.assert_called_once()


def test_daemon_reconnect_preserves_second_owner(monkeypatch):
    from lseg_toolkit.client import session
    from lseg_toolkit.timeseries.client import LSEGDataClient

    opened, closed = MagicMock(), MagicMock()
    monkeypatch.setattr(session, "load_app_key", lambda: None)
    monkeypatch.setattr(session.rd, "open_session", opened)
    monkeypatch.setattr(session.rd, "close_session", closed)
    probe = MagicMock(
        side_effect=[
            RuntimeError("lost session"),
            pd.DataFrame({"name": ["EUR"]}),
            pd.DataFrame({"name": ["EUR"]}),
        ]
    )
    monkeypatch.setattr(session.rd, "get_data", probe)
    worker = ExtractionDaemon(SchedulerConfig(max_retries=1, rate_limit_delay=0))
    with LSEGDataClient(worker.config.client_config()) as other:
        other._ensure_session()
        worker.client = LSEGDataClient(worker.config.client_config())
        try:
            worker._check_session()
            assert opened.call_count == 2 and closed.call_count == 1
            assert session._session_users == 2
        finally:
            worker.stop()
        assert session._session_users == 1
        assert not other.get_data("EUR=", ["name"]).empty
        assert opened.call_count == 2 and closed.call_count == 1
    assert session._session_users == 0 and closed.call_count == 2


def test_incomplete_calendar_rolls_back_writes_before_recording_failure(monkeypatch):
    conn = MagicMock()
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    spec = InstrumentSpec("ZN", "TYc1", AssetClass.BOND_FUTURES, DataShape.OHLCV)
    days = pd.date_range("2025-12-01", periods=2, tz="UTC")
    events = []

    @contextmanager
    def transaction():
        events.append("begin")
        try:
            yield
        except Exception:
            events.append("rollback")
            raise
        else:
            events.append("commit")

    def history(*_args):
        assert events[-1] == "commit"
        events.append("fetch")
        return pd.DataFrame({"close": [100.0]}, index=days[:1])

    def state(*_args, **kwargs):
        assert events[-1] == "rollback"
        assert not kwargs["success"] and "last_date" not in kwargs
        events.append("record failure")

    conn.transaction = transaction
    monkeypatch.setattr(
        job, "_extraction_window", lambda *_a: (days[0].date(), days[1].date())
    )
    monkeypatch.setattr(jobs, "get_instrument_state", lambda *_a: None)
    monkeypatch.setattr(jobs, "_schedule", lambda *_a: days)
    monkeypatch.setattr(
        jobs, "load_timestamps", MagicMock(side_effect=[days[:0], days[:1]])
    )
    monkeypatch.setattr(job, "_fetch_timeseries", history)
    monkeypatch.setattr(
        jobs, "save_timeseries", lambda *_a, **_kw: events.append("rows") or 1
    )
    monkeypatch.setattr(
        jobs, "save_fetch_coverage", lambda *_a: events.append("coverage")
    )
    monkeypatch.setattr(jobs, "upsert_instrument_state", state)
    result = job._extract_instrument(conn, spec, 7, _job_row())
    assert not result.success and "incomplete" in result.error
    assert events == [
        "begin",
        "commit",
        "fetch",
        "begin",
        "rows",
        "coverage",
        "rollback",
        "record failure",
    ]
