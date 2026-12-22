"""Shared offline doubles and opt-in disposable PostgreSQL fixtures."""

from contextlib import contextmanager
from unittest.mock import MagicMock

import httpx
import pandas as pd
import pytest

from lseg_toolkit.timeseries.cache import DateGap
from lseg_toolkit.timeseries.enums import AssetClass, DataShape
from lseg_toolkit.timeseries.prediction_markets.models import Market
from lseg_toolkit.timeseries.scheduler.jobs import _Plan
from lseg_toolkit.timeseries.scheduler.models import InstrumentSpec, JobDefinition


def make_mock_conn(*, fetchone=None, fetchall=None, rowcount=0):
    """Return a connection and the cursor used by its context manager."""
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = fetchone
    cursor.fetchall.return_value = [] if fetchall is None else fetchall
    cursor.rowcount = rowcount
    return conn, cursor


@pytest.fixture
def mock_db():
    return make_mock_conn()


def mock_json_response(payload, status_code=200):
    return httpx.Response(
        status_code,
        json=payload,
        request=httpx.Request("GET", "https://example.invalid"),
    )


def make_ohlcv(index, *, price, volume, **overrides):
    """Build daily bars with a one-point spread on each side of the open."""
    opening = pd.Series(price, index=index)
    return pd.DataFrame(
        {
            "open": opening,
            "high": opening + 1,
            "low": opening - 1,
            "close": opening,
            "volume": volume,
            **overrides,
        },
        index=index,
    )


def make_market(**overrides):
    return Market(
        **{
            "platform_id": 1,
            "market_ticker": "TEST",
            "platform_market_id": "test",
            "title": "Test",
            **overrides,
        }
    )


@pytest.fixture
def fx_spec():
    return InstrumentSpec("EURUSD", "EUR=", AssetClass.FX_SPOT, DataShape.QUOTE)


@pytest.fixture
def treasury_spec():
    return InstrumentSpec("ZN", "TYc1", AssetClass.BOND_FUTURES, DataShape.OHLCV)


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


def run_instrument(job, conn, spec, instrument_id, row):
    """Prepare, fetch and store one instrument the way ``execute`` does."""
    definition = JobDefinition.from_row(_job_row(**row))
    plan = _Plan(spec, instrument_id)
    job._prepare_job(conn, [plan], definition)
    job._fetch_plans([plan], definition.granularity, definition.max_chunk_days)
    return job._extract_instrument(conn, plan, definition.granularity)


def fetch_gap(job, conn, spec, instrument_id, start, end, granularity, chunk_days=30):
    """Fetch and store one gap, raising what the job would record as its error."""
    plan = _Plan(spec, instrument_id, gaps=[DateGap(start, end)])
    job._fetch_plans([plan], granularity, chunk_days)
    if plan.error:
        raise plan.error
    return job._save_chunks(conn, plan, granularity)


def tracking_transaction(conn):
    """Record transaction boundaries alongside caller events and reject nesting."""
    events = []
    active = False

    @contextmanager
    def transaction():
        nonlocal active
        assert not active
        active = True
        events.append("begin")
        try:
            yield
        except Exception:
            events.append("rollback")
            raise
        else:
            events.append("commit")
        finally:
            active = False

    conn.transaction = transaction
    return events


@pytest.fixture
def postgres_dsn():
    """One isolated database per test, even for callers that commit."""
    import psycopg
    from testcontainers.postgres import PostgresContainer

    from lseg_toolkit.timeseries.storage.connection import close_pool
    from lseg_toolkit.timeseries.storage.pg_schema import SCHEMA_SQL

    # Explicit values prevent testcontainers inheriting POSTGRES_* secrets.
    with PostgresContainer(
        "postgres:16-alpine",
        username="scheduler_test",
        password="scheduler_test",
        dbname="scheduler_test",
        driver=None,
    ) as postgres:
        dsn = postgres.get_connection_url()
        with psycopg.connect(dsn) as conn:
            conn.execute(
                SCHEMA_SQL.replace(
                    "CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;", ""
                )
            )
        try:
            yield dsn
        finally:
            close_pool()


@pytest.fixture
def ambient_postgres(postgres_dsn, monkeypatch):
    """Point code that reads TSDB_* settings at the disposable database."""
    from psycopg.conninfo import conninfo_to_dict

    from lseg_toolkit.timeseries.storage.connection import close_pool

    settings = conninfo_to_dict(postgres_dsn)
    for name, key in {
        "HOST": "host",
        "PORT": "port",
        "DATABASE": "dbname",
        "USER": "user",
        "PASSWORD": "password",
    }.items():
        monkeypatch.setenv(f"TSDB_{name}", str(settings[key]))
    monkeypatch.delenv("TSDB_SSLMODE", raising=False)
    close_pool()
    yield postgres_dsn
    close_pool()


@pytest.fixture
def db_conn(postgres_dsn):
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(postgres_dsn, row_factory=dict_row) as conn:
        yield conn
