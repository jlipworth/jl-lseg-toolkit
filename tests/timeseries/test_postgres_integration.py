"""Opt-in PostgreSQL regressions; only disposable test containers are used.

No LSEG sessions or ambient database credentials are used. These tests exercise
ordinary table semantics, not TimescaleDB extension/compression policies.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from unittest.mock import MagicMock

import pandas as pd
import psycopg
import pyarrow.parquet as pq
import pytest
from psycopg.rows import dict_row

from lseg_toolkit.timeseries.config import DatabaseConfig
from lseg_toolkit.timeseries.enums import AssetClass, DataShape, Granularity
from lseg_toolkit.timeseries.export import export_metadata, export_to_parquet
from lseg_toolkit.timeseries.scheduler.config import SchedulerConfig
from lseg_toolkit.timeseries.scheduler.jobs import ExtractionJob
from lseg_toolkit.timeseries.scheduler.models import InstrumentSpec
from lseg_toolkit.timeseries.scheduler.state import (
    create_job,
    get_instrument_states_batch,
)
from lseg_toolkit.timeseries.storage import (
    load_timeseries,
    save_instrument,
    save_timeseries,
)
from lseg_toolkit.timeseries.storage.fetch_coverage import (
    load_fetch_coverage,
    save_fetch_coverage,
)

from .conftest import run_instrument

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "shape,asset,column",
    [
        (DataShape.OHLCV, AssetClass.BOND_FUTURES, "close"),
        (DataShape.QUOTE, AssetClass.FX_SPOT, "bid"),
        (DataShape.RATE, AssetClass.OIS, "rate"),
        (DataShape.BOND, AssetClass.GOVT_YIELD, "yield"),
        (DataShape.FIXING, AssetClass.FIXING, "value"),
    ],
)
def test_all_shapes_copy_upsert_read_export(
    postgres_dsn, tmp_path, shape, asset, column
):
    # Explicit DSN-derived config; never fall back to the operator environment.
    kwargs = psycopg.conninfo.conninfo_to_dict(postgres_dsn)
    config = DatabaseConfig(
        host=kwargs["host"],
        port=int(kwargs.get("port", 5432)),
        database=kwargs["dbname"],
        user=kwargs["user"],
        password=kwargs.get("password", ""),
    )
    index = pd.to_datetime(["2026-01-05 00:00", "2026-01-06 23:00"], utc=True)
    frame = pd.DataFrame({column: [1.0, 2.0]}, index=index)
    with psycopg.connect(postgres_dsn, row_factory=dict_row) as conn:
        instrument = save_instrument(
            conn, "TEST", "Test", asset, "TEST", data_shape=shape
        )
        assert save_timeseries(conn, instrument, frame, Granularity.DAILY) == 2
        assert save_timeseries(conn, instrument, frame * 2, Granularity.DAILY) == 2
        loaded = load_timeseries(conn, "TEST", date(2026, 1, 5), date(2026, 1, 6))
        assert loaded[column].tolist() == [2.0, 4.0]
        save_fetch_coverage(
            conn, instrument, Granularity.DAILY, date(2026, 1, 5), date(2026, 1, 6)
        )
        assert load_fetch_coverage(
            conn, instrument, Granularity.DAILY, date(2026, 1, 5), date(2026, 1, 6)
        ) == [(date(2026, 1, 5), date(2026, 1, 6))]
    files = export_to_parquet(config=config, output_dir=str(tmp_path), symbol="TEST")
    assert len(files) == 1
    assert pq.read_table(files[0]).column(column).to_pylist() == [2.0, 4.0]
    metadata = export_metadata(config=config, output_dir=str(tmp_path))
    assert pq.read_table(metadata["instruments"]).num_rows == 1
    assert pq.read_table(metadata["roll_events"]).num_rows == 0


def test_simultaneous_staging_preserves_public_table(postgres_dsn):
    with psycopg.connect(postgres_dsn, row_factory=dict_row) as conn:
        ids = [
            save_instrument(
                conn,
                f"TEST{i}",
                "Test",
                AssetClass.OIS,
                f"TEST{i}",
                data_shape=DataShape.RATE,
            )
            for i in range(2)
        ]
        conn.execute("CREATE TABLE public._staging_timeseries_rate (sentinel integer)")
        conn.execute("INSERT INTO public._staging_timeseries_rate VALUES (42)")
    barrier = Barrier(2)

    def write(instrument):
        with psycopg.connect(postgres_dsn, row_factory=dict_row) as conn:
            barrier.wait(timeout=10)
            frame = pd.DataFrame(
                {"rate": [float(instrument)]}, index=pd.to_datetime(["2026-01-05"])
            )
            for _ in range(2):
                assert save_timeseries(conn, instrument, frame) == 1
        return instrument

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert set(executor.map(write, ids)) == set(ids)
    with psycopg.connect(postgres_dsn, row_factory=dict_row) as conn:
        assert (
            conn.execute(
                "SELECT sentinel FROM public._staging_timeseries_rate"
            ).fetchone()["sentinel"]
            == 42
        )
        assert (
            conn.execute("SELECT count(*) AS count FROM timeseries_rate").fetchone()[
                "count"
            ]
            == 2
        )
        assert (
            conn.execute(
                "SELECT to_regclass('pg_temp._staging_timeseries_rate') AS relation"
            ).fetchone()["relation"]
            is None
        )


def test_scheduler_partial_calendar_response_rolls_back(postgres_dsn, monkeypatch):
    with psycopg.connect(postgres_dsn, row_factory=dict_row) as conn:
        instrument = save_instrument(
            conn, "ZN", "Treasury", AssetClass.BOND_FUTURES, "TYc1"
        )
        job_id = create_job(
            conn, "test", "treasury_futures", "daily", "0 18 * * mon-fri"
        )
        conn.commit()
        job = ExtractionJob(job_id, MagicMock(), SchedulerConfig())
        spec = InstrumentSpec("ZN", "TYc1", AssetClass.BOND_FUTURES, DataShape.OHLCV)
        # Fixed historical gap, deliberately return only one of its sessions.
        from lseg_toolkit.timeseries.cache import DateGap, detect_gaps
        from lseg_toolkit.timeseries.scheduler import jobs

        def gaps(*args, **kwargs):
            if kwargs.get("refresh_mutable") is False:
                return detect_gaps(
                    conn,
                    "ZN",
                    date(2026, 1, 5),
                    date(2026, 1, 7),
                    Granularity.DAILY,
                    refresh_mutable=False,
                )
            return [DateGap(date(2026, 1, 5), date(2026, 1, 7))]

        monkeypatch.setattr(jobs, "detect_gaps", gaps)
        job.client.get_history.return_value = pd.DataFrame(
            {"close": [100.0]}, index=pd.to_datetime(["2026-01-05"])
        )
        result = run_instrument(
            job,
            conn,
            spec,
            instrument,
            {"granularity": "daily", "lookback_days": 5, "max_chunk_days": 30},
        )
        assert not result.success
        state = get_instrument_states_batch(conn, job_id, [instrument])[instrument]
        assert state["last_success_date"] is None
        assert state["consecutive_failures"] == 1
        assert load_timeseries(conn, "ZN").empty
        assert (
            load_fetch_coverage(
                conn, instrument, Granularity.DAILY, date(2026, 1, 5), date(2026, 1, 7)
            )
            == []
        )
        assert conn.execute("SELECT 1 AS usable").fetchone()["usable"] == 1


def test_scheduler_sql_error_records_failure_in_usable_transaction(
    postgres_dsn, monkeypatch
):
    with psycopg.connect(postgres_dsn, row_factory=dict_row) as conn:
        instrument = save_instrument(
            conn, "EURUSD", "FX", AssetClass.FX_SPOT, "EUR=", data_shape=DataShape.QUOTE
        )
        job_id = create_job(
            conn, "sql_failure", "fx_spot", "hourly", "0 18 * * mon-fri"
        )
        conn.commit()
        job = ExtractionJob(job_id, MagicMock(), SchedulerConfig())
        spec = InstrumentSpec("EURUSD", "EUR=", AssetClass.FX_SPOT, DataShape.QUOTE)

        def sql_error(**_kwargs):
            conn.execute("SELECT missing_column FROM instruments")

        job.client.get_history.side_effect = sql_error
        result = run_instrument(
            job,
            conn,
            spec,
            instrument,
            {"instrument_group": "fx_spot", "granularity": "hourly"},
        )
        assert not result.success
        state = get_instrument_states_batch(conn, job_id, [instrument])[instrument]
        assert state["consecutive_failures"] == 1
        assert state["last_success_date"] is None
        assert conn.execute("SELECT 1 AS usable").fetchone()["usable"] == 1


def test_continuous_registration_copy_conflicts_and_roll_retries(
    postgres_dsn, monkeypatch
):
    from lseg_toolkit.timeseries.models import RollEvent
    from lseg_toolkit.timeseries.storage import (
        get_roll_events,
        save_roll_event,
        save_roll_events,
    )

    monkeypatch.setenv("TSDB_BATCH_SIZE", "1")
    with psycopg.connect(postgres_dsn, row_factory=dict_row) as conn:
        ident = save_instrument(
            conn,
            "ZN",
            "Treasury",
            AssetClass.BOND_FUTURES,
            "TYc1",
            continuous_type="continuous",
        )
        assert (
            conn.execute(
                "SELECT underlying FROM instrument_futures WHERE instrument_id = %s",
                [ident],
            ).fetchone()["underlying"]
            == "TY"
        )
        frame = pd.DataFrame(
            {"close": [1, 2, 3], "source_contract": ["stale", r"\N", "TY\\H\t6\n\r"]},
            index=pd.to_datetime(["2026-01-02", "2026-01-03", "2026-01-02"]),
        )
        assert save_timeseries(conn, ident, frame) == 2
        assert save_timeseries(conn, ident, frame.assign(close=0), upsert=False) == 0
        loaded = load_timeseries(conn, "ZN")
        assert loaded.close.tolist() == [3.0, 2.0]
        assert loaded.source_contract.tolist() == ["TY\\H\t6\n\r", r"\N"]
        values = (date(2026, 3, 2), "TYH6", "TYM6", 100.0, 101.0, "volume")
        event = RollEvent(*values)
        save_roll_events(conn, "ZN", [event, event])
        first = save_roll_event(conn, "ZN", *values)
        assert save_roll_event(conn, "ZN", *values) == first
        assert len(get_roll_events(conn, "ZN")) == 1


def test_late_fixing_is_stored_by_a_later_run(postgres_dsn, monkeypatch):
    today = datetime.now(UTC).date()
    days = [d.date() for d in pd.bdate_range(today - timedelta(days=9), today)]
    days = [day for day in days if day < today]
    spec = InstrumentSpec("SOFR", "USDSOFR=", AssetClass.FIXING, DataShape.FIXING)
    row = {"granularity": "daily", "lookback_days": 9, "max_chunk_days": 30}
    published = days[:-1]
    with psycopg.connect(postgres_dsn, row_factory=dict_row) as conn:
        instrument = save_instrument(
            conn, "SOFR", "", AssetClass.FIXING, "USDSOFR=", data_shape=DataShape.FIXING
        )
        job_id = create_job(
            conn, "fixings", "benchmark_fixings", "daily", "0 22 * * mon-fri"
        )
        conn.commit()
        job = ExtractionJob(job_id, MagicMock(), SchedulerConfig())

        def fetch(*, start, end, **_kwargs):
            # LSEG excludes the start date of a daily request.
            wanted = [day for day in published if start < day.isoformat() <= end]
            return pd.DataFrame(
                {"FIXING_1": [4.17] * len(wanted)}, index=pd.to_datetime(wanted)
            )

        job.client.get_history.side_effect = fetch
        assert run_instrument(job, conn, spec, instrument, row).success
        published = days  # The last value appears after the first run.
        assert run_instrument(job, conn, spec, instrument, row).success
        assert list(load_timeseries(conn, "SOFR").index.date) == days


def test_cache_replaces_a_partial_bar_and_accepts_an_isolated_hole(
    ambient_postgres, monkeypatch
):
    from lseg_toolkit.timeseries.cache import CacheConfig, DataCache

    start, end = date(2025, 6, 16), date(2025, 6, 23)
    with psycopg.connect(ambient_postgres, row_factory=dict_row) as conn:
        instrument = save_instrument(conn, "ZB", "", AssetClass.BOND_FUTURES, "USc1")
        partial = pd.DataFrame({"close": [1.0]}, index=pd.to_datetime([end]))
        save_timeseries(conn, instrument, partial)
    # LSEG has no USc1 bar for 2025-06-18, and 2025-06-19 is a holiday.
    index = pd.to_datetime(["2025-06-16", "2025-06-17", "2025-06-20", "2025-06-23"])
    provider = MagicMock(
        return_value=pd.DataFrame({"TRDPRC_1": [2.0] * 4}, index=index)
    )
    with DataCache(CacheConfig(validate_instruments=False), MagicMock()) as cache:
        cache.client.get_history = provider
        for _ in range(2):
            assert cache.get_or_fetch("ZB", start, end).close.tolist() == [2.0] * 4
    provider.assert_called_once()


def test_fomc_resync_corrects_a_stored_decision(db_conn):
    from lseg_toolkit.timeseries.fomc.fetcher import build_fomc_meetings
    from lseg_toolkit.timeseries.fomc.models import FOMCMeeting
    from lseg_toolkit.timeseries.fomc.storage import (
        get_fomc_meetings,
        upsert_fomc_meetings,
    )

    july, september = date(2024, 7, 31), date(2024, 9, 18)
    wrong = FOMCMeeting(
        meeting_date=september,
        rate_upper=5.5,
        rate_lower=5.25,
        rate_change_bps=0,
        decision="hold",
        source="fedtools",
    )
    upsert_fomc_meetings(db_conn, [wrong])
    rates = {date(2024, 8, 1): 5.5, september: 5.5, date(2024, 9, 19): 5.0}
    rows = [{"date": d, "upper": u, "lower": u - 0.25} for d, u in rates.items()]
    upsert_fomc_meetings(db_conn, build_fomc_meetings([july, september], rows))
    (stored,) = get_fomc_meetings(db_conn, september, september)
    assert (stored["decision"], stored["rate_change_bps"]) == ("cut", -50)
    assert float(stored["rate_upper"]) == 5.0


def test_boc_sync_replaces_rows_dated_by_effective_date(db_conn, monkeypatch):
    from lseg_toolkit.timeseries import boc

    announced, effective = date(2024, 6, 5), date(2024, 6, 6)
    april, noted = date(2024, 4, 10), date(2023, 7, 13)
    boc.upsert_boc_meetings(
        db_conn,
        [
            boc.BoCMeeting(meeting_date=day, source=source, **extra)
            for day, source, extra in [
                (effective, "valet+boc_calendar", {"rate_upper": 4.75}),
                # Rows somebody worked on are kept.
                (noted, "valet+boc_calendar", {"statement_url": "https://x"}),
                (date(2024, 3, 7), "manual", {"rate_upper": 5.0}),
                (announced, "boc_calendar", {}),
            ]
        ],
    )
    known = []

    def dates(stored):
        known.append(set(stored))
        return [april, announced]

    rates = {april: 5.0, date(2024, 4, 11): 5.0, announced: 5.0, effective: 4.75}
    monkeypatch.setattr(boc.fetcher, "fetch_decision_dates", dates)
    monkeypatch.setattr(boc.fetcher, "fetch_future_boc_meetings", list)

    # Without rates, the old rows are the only record of the change.
    monkeypatch.setattr(boc.fetcher, "fetch_target_rate_history", dict)
    boc.sync_boc_meetings(db_conn)
    assert len(boc.get_boc_meetings(db_conn)) == 5

    monkeypatch.setattr(boc.fetcher, "fetch_target_rate_history", lambda: rates)
    for _ in range(2):
        boc.sync_boc_meetings(db_conn)
    stored = {m["meeting_date"]: m for m in boc.get_boc_meetings(db_conn)}
    assert sorted(stored) == [noted, date(2024, 3, 7), april, announced]
    assert (stored[announced]["decision"], stored[announced]["rate_change_bps"]) == (
        "cut",
        -25,
    )
    # 2024 is known once the row from the schedule has its decision.
    assert known == [set(), set(), {april, announced}]


def test_year_with_unconfirmed_meetings_is_not_known(db_conn):
    """A past meeting stored from the schedule only, as without a FRED key."""
    from lseg_toolkit.timeseries import ecb
    from lseg_toolkit.timeseries._meetings import storage

    listed = [date(2024, 1, 25), date(2025, 1, 30), date(2025, 3, 6)]
    ecb.upsert_ecb_meetings(
        db_conn,
        [ecb.ECBMeeting(meeting_date=day, source="listed") for day in listed]
        + [
            ecb.ECBMeeting(meeting_date=date(2024, 3, 7), source="ecb_calendar"),
            ecb.ECBMeeting(meeting_date=date(2025, 4, 17), source="manual"),
            ecb.ECBMeeting(meeting_date=date(2999, 1, 1), source="ecb_calendar"),
        ],
    )
    known = []
    storage.sync_meetings(
        db_conn,
        "ecb_meetings",
        lambda dates: known.extend(dates) or [],
        "ECB",
        source="listed",
    )
    assert known == listed[1:]


@pytest.mark.usefixtures("ambient_postgres")
def test_extraction_requests_each_settled_date_once(monkeypatch, db_conn):
    """Coverage, rows and planning agree through the real schema."""
    from lseg_toolkit.timeseries import pipeline
    from lseg_toolkit.timeseries.config import TimeSeriesConfig

    client = MagicMock()

    def history(rics, start, end, **_kwargs):
        days = pd.bdate_range(pd.Timestamp(start) + timedelta(days=1), end)
        return pd.DataFrame({"BID": 1.0, "ASK": 1.2}, index=days)

    client.get_history.side_effect = history
    monkeypatch.setattr(pipeline, "get_client", lambda: client)

    def extract(start, end, **options):
        config = TimeSeriesConfig(
            symbols=["EURUSD"],
            asset_class=AssetClass.FX_SPOT,
            start_date=start,
            end_date=end,
            export_parquet=False,
            **options,
        )
        result = pipeline.TimeSeriesExtractionPipeline(config, verbose=False).run()
        assert result.failure_count == 0, result.results
        return result.total_rows

    whole = date(2026, 1, 5), date(2026, 1, 30)
    assert extract(date(2026, 1, 12), date(2026, 1, 16)) == 5
    assert extract(*whole) == 15
    calls = client.get_history.call_count
    assert extract(*whole) == 0
    assert client.get_history.call_count == calls
    assert extract(*whole, refresh=True) == 20
    stored = load_timeseries(db_conn, "EURUSD", *whole)
    assert len(stored) == 20


def test_failed_kalshi_market_rolls_back_alone(postgres_dsn, db_conn, monkeypatch):
    """Markets share one connection, each with its own transaction."""
    from lseg_toolkit.timeseries.prediction_markets.kalshi import extractor
    from lseg_toolkit.timeseries.prediction_markets.schema import PM_SCHEMA_SQL

    db_conn.execute(PM_SCHEMA_SQL)
    db_conn.commit()
    markets = {
        ticker: {
            "ticker": ticker,
            "status": "active",
            "open_time": "2026-01-05T00:00:00Z",
            "close_time": "2026-01-07T00:00:00Z",
            "volume_fp": "5",
        }
        for ticker in ("A", "B", "C")
    }
    client = MagicMock()
    client.__enter__.return_value = client
    client.list_markets.return_value = list(markets.values())
    client.get_last_trade_time.return_value = datetime(2026, 1, 6, tzinfo=UTC)
    client.get_market.side_effect = lambda ticker: (
        markets[ticker] | {"status": "finalized", "result": "yes"}
    )
    client.get_candlesticks_batch.side_effect = lambda tickers, start_ts: {
        ticker: [{"end_period_ts": 1767744000}] for ticker in tickers
    }
    monkeypatch.setattr(extractor, "SERIES_TICKERS", ["FED"])
    monkeypatch.setattr(extractor, "KalshiClient", lambda: client)
    monkeypatch.setattr(extractor, "sync_fomc_meetings", lambda _conn: None)

    def state():
        rows = db_conn.execute(
            """SELECT market_ticker, status, COUNT(ts) AS bars FROM pm_markets m
               LEFT JOIN pm_candlesticks c ON c.market_id = m.id
               GROUP BY 1, 2 ORDER BY 1"""
        ).fetchall()
        db_conn.commit()
        return [tuple(row.values()) for row in rows]

    assert extractor.daily_refresh(db_conn)["failed_count"] == 0
    assert state() == [(ticker, "active", 1) for ticker in "ABC"]

    # All three settle, but B's row is rejected after its candles were written.
    client.list_markets.return_value = []
    db_conn.execute("DELETE FROM pm_candlesticks")
    db_conn.execute(
        """ALTER TABLE pm_markets ADD CHECK
           (market_ticker <> 'B' OR status <> 'settled')"""
    )
    db_conn.commit()
    assert extractor.daily_refresh(db_conn)["failed_markets"] == ["B"]
    assert state() == [("A", "settled", 1), ("B", "active", 0), ("C", "settled", 1)]
