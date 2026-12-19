"""Tests for timeseries scheduler.

Tests cover:
- Universe building from constants
- Job CRUD operations
- Extraction with mocked LSEG client
- State management
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch
from uuid import uuid4

import pandas as pd
import pytest

from lseg_toolkit.timeseries.enums import AssetClass, DataShape, Granularity
from lseg_toolkit.timeseries.scheduler.config import SchedulerConfig
from lseg_toolkit.timeseries.scheduler.default_jobs import ensure_ff_strip_jobs
from lseg_toolkit.timeseries.scheduler.jobs import ExtractionJob
from lseg_toolkit.timeseries.scheduler.models import InstrumentSpec, JobRunResult
from lseg_toolkit.timeseries.scheduler.universes import (
    build_universe,
    get_available_groups,
)


class TestUniverseBuilding:
    """Tests for instrument universe building."""

    def test_get_available_groups_not_empty(self):
        """Available groups list should not be empty."""
        from lseg_toolkit.timeseries.scheduler.models import InstrumentGroup

        groups = get_available_groups()
        assert [group.value for group in InstrumentGroup] == groups
        assert InstrumentGroup.STIR_FF == "stir_ff"
        assert len(groups) > 0
        assert "benchmark_fixings" in groups
        assert "fx_spot" in groups
        assert "treasury_futures" in groups
        assert "stir_ff" in groups

    def test_build_universe_benchmark_fixings(self):
        """Build benchmark fixings universe."""
        instruments = build_universe("benchmark_fixings")

        assert len(instruments) == 4
        assert all(isinstance(i, InstrumentSpec) for i in instruments)

        # Check SOFR is included
        sofr = next((i for i in instruments if i.symbol == "SOFR"), None)
        assert sofr is not None
        assert sofr.ric == "USDSOFR="
        assert sofr.asset_class == AssetClass.FIXING
        assert sofr.data_shape == DataShape.FIXING

    def test_build_universe_fx_spot(self):
        """Build FX spot universe."""
        instruments = build_universe("fx_spot")

        assert len(instruments) == 11
        assert all(i.data_shape == DataShape.QUOTE for i in instruments)

        # Check EURUSD
        eurusd = next((i for i in instruments if i.symbol == "EURUSD"), None)
        assert eurusd is not None
        assert eurusd.ric == "EUR="
        assert eurusd.asset_class == AssetClass.FX_SPOT

    def test_build_universe_treasury_futures(self):
        """Build treasury futures universe."""
        instruments = build_universe("treasury_futures")

        assert len(instruments) == 8
        assert all(i.data_shape == DataShape.OHLCV for i in instruments)
        assert all(i.asset_class == AssetClass.BOND_FUTURES for i in instruments)

        # Check ZN (10-year)
        zn = next((i for i in instruments if i.symbol == "ZN"), None)
        assert zn is not None
        assert zn.ric == "TYc1"

    def test_build_universe_unknown_group_raises(self):
        """Unknown group should raise ValueError."""
        with pytest.raises(ValueError, match="Unknown instrument group"):
            build_universe("nonexistent_group")

    def test_all_groups_build_successfully(self):
        """All registered groups should build without error."""
        for group in get_available_groups():
            instruments = build_universe(group)
            assert len(instruments) > 0, f"Group {group} returned empty universe"
            assert all(isinstance(i, InstrumentSpec) for i in instruments), (
                f"Group {group} returned non-InstrumentSpec"
            )


class TestSchedulerConfig:
    """Tests for scheduler configuration."""

    def test_default_config(self):
        """Default config should have sensible values."""
        config = SchedulerConfig()

        assert config.max_workers >= 1
        assert config.rate_limit_delay >= 0
        assert config.max_rics_per_batch > 0
        assert config.intraday_retention_days > 0
        assert config.max_retries >= 0

    def test_config_from_env(self):
        """Config should load from environment."""
        with patch.dict(
            "os.environ",
            {
                "SCHEDULER_MAX_WORKERS": "8",
                "SCHEDULER_RATE_LIMIT": "0.1",
            },
        ):
            config = SchedulerConfig.from_env()
            assert config.max_workers == 8
            assert config.rate_limit_delay == 0.1


class TestInstrumentSpec:
    """Tests for InstrumentSpec dataclass."""

    def test_instrument_spec_creation(self):
        """InstrumentSpec should be creatable with required fields."""
        spec = InstrumentSpec(
            symbol="SOFR",
            ric="USDSOFR=",
            asset_class=AssetClass.FIXING,
            data_shape=DataShape.FIXING,
        )

        assert spec.symbol == "SOFR"
        assert spec.ric == "USDSOFR="
        assert spec.asset_class == AssetClass.FIXING
        assert spec.data_shape == DataShape.FIXING
        assert spec.name is None

    def test_instrument_spec_with_name(self):
        """InstrumentSpec should accept optional name."""
        spec = InstrumentSpec(
            symbol="ZN",
            ric="TYc1",
            asset_class=AssetClass.BOND_FUTURES,
            data_shape=DataShape.OHLCV,
            name="10-Year T-Note Future",
        )

        assert spec.name == "10-Year T-Note Future"


class TestDefaultJobs:
    """Tests for default scheduler job helpers."""

    @patch("lseg_toolkit.timeseries.scheduler.default_jobs.create_job")
    @patch("lseg_toolkit.timeseries.scheduler.default_jobs.get_job_by_name")
    def test_ensure_ff_strip_jobs_creates_missing_jobs(
        self, mock_get_job_by_name, mock_create_job
    ):
        """Missing FF strip jobs should be created."""
        mock_get_job_by_name.return_value = None

        result = ensure_ff_strip_jobs(MagicMock())

        assert result["STIR_FF_STRIP_DAILY"] == "created"
        assert result["STIR_FF_STRIP_HOURLY"] == "created"
        assert mock_create_job.call_count == 2

    @patch("lseg_toolkit.timeseries.scheduler.default_jobs.create_job")
    @patch("lseg_toolkit.timeseries.scheduler.default_jobs.get_job_by_name")
    def test_ensure_ff_strip_jobs_skips_existing_jobs(
        self, mock_get_job_by_name, mock_create_job
    ):
        """Existing FF strip jobs should not be recreated."""
        mock_get_job_by_name.return_value = {"id": 1}

        result = ensure_ff_strip_jobs(MagicMock())

        assert result["STIR_FF_STRIP_DAILY"] == "exists"
        assert result["STIR_FF_STRIP_HOURLY"] == "exists"
        mock_create_job.assert_not_called()


@pytest.mark.integration
class TestJobCRUD:
    """Database CRUD tests use only a disposable, explicitly created container.

    Run with ``pytest -m integration tests/timeseries/test_scheduler.py`` and
    Docker available. Ambient production database credentials are never read.
    """

    @pytest.fixture
    def db_conn(self):
        import psycopg
        from psycopg.rows import dict_row
        from testcontainers.postgres import PostgresContainer

        from lseg_toolkit.timeseries.storage.pg_schema import SCHEMA_SQL

        # Explicit values prevent testcontainers inheriting POSTGRES_* secrets.
        # Per-test container teardown removes even explicitly committed rows.
        with (
            PostgresContainer(
                "postgres:16-alpine",
                username="scheduler_test",
                password="scheduler_test",
                dbname="scheduler_test",
                driver=None,
            ) as postgres,
            psycopg.connect(
                postgres.get_connection_url(), row_factory=dict_row
            ) as conn,
        ):
            # CRUD uses ordinary PostgreSQL tables, not hypertables. Reuse
            # production table DDL without installing the Timescale extension.
            conn.execute(
                SCHEMA_SQL.replace(
                    "CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;", ""
                )
            )
            conn.commit()
            yield conn

    def test_create_job(self, db_conn):
        """Test creating a new job."""
        from lseg_toolkit.timeseries.scheduler.state import create_job, get_job_by_name

        job_name = f"test_job_{uuid4().hex[:8]}"
        job_id = create_job(
            db_conn,
            name=job_name,
            instrument_group="benchmark_fixings",
            granularity="daily",
            schedule_cron="0 18 * * mon-fri",
        )
        db_conn.commit()

        assert job_id > 0

        # Verify job exists
        job = get_job_by_name(db_conn, job_name)
        assert job is not None
        assert job["instrument_group"] == "benchmark_fixings"
        assert job["granularity"] == "daily"

    def test_list_jobs(self, db_conn):
        """Test listing jobs."""
        from lseg_toolkit.timeseries.scheduler.state import (
            create_job,
            get_all_jobs,
            get_enabled_jobs,
        )

        # Create test jobs
        job1_name = f"job1_{uuid4().hex[:8]}"
        job2_name = f"job2_{uuid4().hex[:8]}"
        create_job(
            db_conn,
            name=job1_name,
            instrument_group="fx_spot",
            granularity="daily",
            schedule_cron="0 18 * * *",
            enabled=True,
        )
        create_job(
            db_conn,
            name=job2_name,
            instrument_group="benchmark_fixings",
            granularity="daily",
            schedule_cron="0 17 * * *",
            enabled=False,
        )
        db_conn.commit()

        all_jobs = get_all_jobs(db_conn)
        enabled_jobs = get_enabled_jobs(db_conn)

        assert len(all_jobs) >= 2
        assert len(enabled_jobs) >= 1
        assert any(j["name"] == job1_name for j in enabled_jobs)


class TestExtractionMocked:
    """Tests for extraction with mocked LSEG client."""

    @pytest.fixture
    def mock_client(self):
        """Create mock LSEG client."""
        client = MagicMock()

        # Mock get_history to return sample data
        def mock_get_history(rics, start, end, interval):
            assert rics and interval == "daily"
            dates = pd.date_range(start=start, end=end, freq="B")
            data = {
                "Date": dates,
                "FIXING": [4.5 + i * 0.01 for i in range(len(dates))],
            }
            df = pd.DataFrame(data)
            df.set_index("Date", inplace=True)
            return df

        client.get_history.side_effect = mock_get_history
        return client

    def test_mock_client_returns_data(self, mock_client):
        """Mock client should return DataFrame."""
        df = mock_client.get_history(
            rics="USDSOFR=",
            start="2024-01-01",
            end="2024-01-31",
            interval="daily",
        )

        assert df is not None
        assert not df.empty
        assert "FIXING" in df.columns

    @patch("lseg_toolkit.timeseries.scheduler.jobs.save_timeseries")
    @patch("lseg_toolkit.timeseries.fed_funds.fetch_fed_funds_hourly")
    def test_ff_continuous_hourly_uses_special_fetcher(
        self, mock_fetch_hourly, mock_save_timeseries
    ):
        """FF_CONTINUOUS hourly scheduler path should use Fed Funds fetcher."""
        dates = pd.date_range("2026-03-01 22:00", periods=2, freq="h")
        mock_fetch_hourly.return_value = pd.DataFrame(
            {
                "mid": [96.37, 96.36],
                "close": [96.37, 96.36],
                "session_date": [pd.Timestamp("2026-03-02").date()] * 2,
                "source_contract": ["FFJ26", "FFJ26"],
            },
            index=dates,
        )
        mock_save_timeseries.return_value = 2

        job = ExtractionJob(job_id=1, client=MagicMock(), config=SchedulerConfig())
        spec = InstrumentSpec(
            symbol="FF_CONTINUOUS",
            ric="FFc1",
            asset_class=AssetClass.STIR_FUTURES,
            data_shape=DataShape.OHLCV,
            name="30-Day Fed Funds Continuous",
        )

        rows = job._fetch_gap(
            conn=MagicMock(),
            spec=spec,
            instrument_id=123,
            start_date=pd.Timestamp("2026-03-01").date(),
            end_date=pd.Timestamp("2026-03-03").date(),
            granularity=Granularity.HOURLY,
            max_chunk_days=30,
        )

        assert rows == 2
        mock_fetch_hourly.assert_called_once()
        assert mock_fetch_hourly.call_args.kwargs["rank"] == 1
        mock_save_timeseries.assert_called_once()

    @patch("lseg_toolkit.timeseries.scheduler.jobs.save_timeseries")
    @patch("lseg_toolkit.timeseries.fed_funds.fetch_fed_funds_hourly")
    def test_ff_continuous_rank_two_hourly_uses_special_fetcher(
        self, mock_fetch_hourly, mock_save_timeseries
    ):
        """FF_CONTINUOUS_2 should route to the FF rank-2 fetcher."""
        dates = pd.date_range("2026-03-01 22:00", periods=2, freq="h")
        mock_fetch_hourly.return_value = pd.DataFrame(
            {
                "mid": [96.37, 96.36],
                "close": [96.37, 96.36],
                "session_date": [pd.Timestamp("2026-03-02").date()] * 2,
                "source_contract": ["FFK26", "FFK26"],
            },
            index=dates,
        )
        mock_save_timeseries.return_value = 2

        job = ExtractionJob(job_id=1, client=MagicMock(), config=SchedulerConfig())
        spec = InstrumentSpec(
            symbol="FF_CONTINUOUS_2",
            ric="FFc2",
            asset_class=AssetClass.STIR_FUTURES,
            data_shape=DataShape.OHLCV,
            name="30-Day Fed Funds Continuous Rank 2",
        )

        rows = job._fetch_gap(
            conn=MagicMock(),
            spec=spec,
            instrument_id=123,
            start_date=pd.Timestamp("2026-03-01").date(),
            end_date=pd.Timestamp("2026-03-03").date(),
            granularity=Granularity.HOURLY,
            max_chunk_days=30,
        )

        assert rows == 2
        mock_fetch_hourly.assert_called_once()
        assert mock_fetch_hourly.call_args.kwargs["rank"] == 2
        mock_save_timeseries.assert_called_once()

    def test_stir_universe_includes_ff_continuous(self):
        """STIR universe should include the canonical FF continuous symbol."""
        instruments = build_universe("stir_futures")
        ff = next((i for i in instruments if i.symbol == "FF_CONTINUOUS"), None)
        assert ff is not None
        assert ff.ric == "FFc1"
        assert ff.asset_class == AssetClass.STIR_FUTURES

    def test_stir_ff_universe_only_contains_ff_continuous(self):
        """FF-only universe should contain the full 12-rank FF strip."""
        instruments = build_universe("stir_ff")
        assert len(instruments) == 12
        assert instruments[0].symbol == "FF_CONTINUOUS"
        assert instruments[0].ric == "FFc1"
        assert instruments[-1].symbol == "FF_CONTINUOUS_12"
        assert instruments[-1].ric == "FFc12"


class TestJobRunResult:
    """Tests for JobRunResult dataclass."""

    def test_job_run_result_creation(self):
        """JobRunResult should be creatable."""
        result = JobRunResult(
            job_id=1,
            run_id=100,
            status="completed",
            instruments_total=4,
            instruments_success=4,
            instruments_failed=0,
            rows_extracted=120,
            errors=[],
        )

        assert result.job_id == 1
        assert result.status == "completed"
        assert result.instruments_success == 4
        assert result.rows_extracted == 120
        assert len(result.errors) == 0

    def test_job_run_result_with_errors(self):
        """JobRunResult should handle errors."""
        result = JobRunResult(
            job_id=1,
            run_id=101,
            status="partial",
            instruments_total=4,
            instruments_success=3,
            instruments_failed=1,
            rows_extracted=90,
            errors=["CORRA: Connection timeout"],
        )

        assert result.status == "partial"
        assert result.instruments_failed == 1
        assert len(result.errors) == 1
        assert "CORRA" in result.errors[0]


def test_rate_decision_job_specs_cover_all_six_groups():
    from lseg_toolkit.timeseries.scheduler.default_jobs import (
        RATE_DECISION_JOB_SPECS,
    )

    groups = {spec.instrument_group for spec in RATE_DECISION_JOB_SPECS}
    assert groups == {
        "ois_usd",
        "ois_eur",
        "ois_gbp",
        "ois_g7_other",
        "benchmark_fixings",
        "euribor_fixings",
    }


def test_rate_decision_job_specs_use_consistent_cron_and_lookback():
    from lseg_toolkit.timeseries.scheduler.default_jobs import (
        RATE_DECISION_JOB_SPECS,
    )

    for spec in RATE_DECISION_JOB_SPECS:
        assert spec.granularity == "daily"
        assert spec.schedule_cron == "0 22 * * mon-fri"
        assert spec.lookback_days == 365


class TestDisposableDatabaseSafety:
    def test_crud_tests_are_integration_only(self):
        assert any(mark.name == "integration" for mark in TestJobCRUD.pytestmark)

    @patch("lseg_toolkit.timeseries.config.DatabaseConfig.from_env")
    @patch("psycopg.connect")
    @patch("testcontainers.postgres.PostgresContainer")
    def test_fixture_ignores_ambient_database_and_cleans_up(
        self, container_class, connect, from_env, monkeypatch
    ):
        monkeypatch.setenv("PGHOST", "production.invalid")
        monkeypatch.setenv("POSTGRES_PASSWORD", "must-not-be-used")
        from_env.side_effect = AssertionError("Must not load production database")
        container = container_class.return_value.__enter__.return_value
        container.get_connection_url.return_value = "postgresql://disposable-test"
        conn = connect.return_value.__enter__.return_value
        fixture = TestJobCRUD.db_conn.__wrapped__(None)
        assert next(fixture) is conn
        container_class.assert_called_once_with(
            "postgres:16-alpine",
            username="scheduler_test",
            password="scheduler_test",
            dbname="scheduler_test",
            driver=None,
        )
        assert connect.call_args.args == ("postgresql://disposable-test",)
        from_env.assert_not_called()
        assert (
            "CREATE TABLE IF NOT EXISTS scheduler_jobs"
            in conn.execute.call_args.args[0]
        )
        assert "CREATE EXTENSION" not in conn.execute.call_args.args[0]
        with pytest.raises(StopIteration):
            next(fixture)
        container_class.return_value.__exit__.assert_called_once()
        connect.return_value.__exit__.assert_called_once()


def test_universe_symbols_are_consistent_across_all_groups():
    definitions = {}
    for group in get_available_groups():
        for spec in build_universe(group):
            identity = (spec.ric, spec.asset_class, spec.data_shape)
            assert definitions.setdefault(spec.symbol, identity) == identity, (
                group,
                spec,
            )
    assert definitions["HSI"] == (".HSI", AssetClass.EQUITY_INDEX, DataShape.OHLCV)
    assert definitions["HSI_FUT"] == (
        "HSIc1",
        AssetClass.INDEX_FUTURES,
        DataShape.OHLCV,
    )


def test_rate_decision_ois_jobs_cover_full_g7_without_duplicates():
    from lseg_toolkit.timeseries.scheduler.default_jobs import RATE_DECISION_JOB_SPECS

    jobs = {
        s.name: s.instrument_group
        for s in RATE_DECISION_JOB_SPECS
        if s.name.startswith("ois_")
    }
    assert set(jobs) == {
        "ois_usd_daily",
        "ois_eur_daily",
        "ois_gbp_daily",
        "ois_g7_daily",
    }
    scheduled = [i.ric for group in jobs.values() for i in build_universe(group)]
    assert len(scheduled) == len(set(scheduled))
    full = {i.ric for i in build_universe("ois_g7")}
    assert len(full) == 64
    assert full <= set(scheduled)


def test_ordered_universe_snapshots():
    """Pin all five fields and order without duplicating 558 InstrumentSpec rows."""
    import hashlib
    import json
    from dataclasses import astuple

    # Captured before consolidating builders. Review changed groups before
    # updating their sizes and digests for intentional instrument changes.
    expected = {
        "treasury_futures": (8, "7698944e2f62abcad2ac97bd660be233"),
        "european_bond_futures": (5, "859100a90ff2641852ccb24c71b67673"),
        "asian_bond_futures": (1, "09174d81ef89a1689bf4d89433ea75ed"),
        "index_futures": (25, "b3ee0272bc52513198f2976c0ab07a6f"),
        "fx_futures": (6, "667aebfc670ce80f0def7dd36330c0f3"),
        "commodity_futures": (24, "59c9b8d5083862335923a0d539ac8941"),
        "stir_futures": (6, "7378ae0d78f8745424445e3cb4881122"),
        "stir_ff": (12, "98533c5f6d2faffed7bc26e34696e682"),
        "fx_spot": (11, "c3b4e7506f91be95bf003e664bb015a2"),
        "ois_usd": (23, "bdf011fba36ecc9e63f0d402a424853f"),
        "ois_eur": (8, "2b10de4c53428ea38493ab33eb659b38"),
        "ois_gbp": (14, "8739cea7378ac13c3890832a7bee4d30"),
        "ois_g7": (64, "d2c3cc07cbecf878ba68e0ce5d05d4c6"),
        "ois_g7_other": (40, "7f3979352003960c6ef3d79fcedd9da1"),
        "irs_usd": (10, "ded1257ff1fac42d7969005946bfabe0"),
        "irs_eur": (17, "0fc4053c23afc2f4d1ddde27f411e2e3"),
        "irs_gbp": (17, "413c707daea8cdfcefd7a626373a9272"),
        "fra_usd": (9, "f0e2e2259c73c6ca47302cd9c2cb1337"),
        "fra_eur": (8, "d50b6dcf4e568b36a05611fa8de16aba"),
        "fra_gbp": (8, "92a6df3c6c27b15e9a27a287c4b39bae"),
        "repo_usd": (8, "8baf4c73c4c993658a684f6dcf4aedc5"),
        "ust_yields": (13, "7d49a51d38c95274e2752ddd11e7c995"),
        "de_yields": (18, "c45b5af4ad7d6768acef98da9ce28caa"),
        "gb_yields": (20, "0880f5593b0c82c15cb58ebc2d5e3643"),
        "sovereign_g7": (134, "5f1414d561061821cab6f621c9a305ce"),
        "equity_indices": (33, "c0c1862a518eaad78f96a44326d081dd"),
        "volatility_indices": (8, "6564614444aea91a02bd3ae07303ee4d"),
        "benchmark_fixings": (4, "542a6d12f4192ad5ddbafeac2d431248"),
        "euribor_fixings": (4, "4a61675758dcedf6a37f890153fdc92b"),
    }
    assert get_available_groups() == list(expected)
    for group, (count, fingerprint) in expected.items():
        rows = [astuple(spec) for spec in build_universe(group)]
        assert len(rows) == count, group
        payload = json.dumps(rows).encode()
        assert hashlib.blake2b(payload, digest_size=16).hexdigest() == fingerprint, (
            group
        )
