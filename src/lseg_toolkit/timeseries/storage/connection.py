"""
Database connection management for TimescaleDB/PostgreSQL storage.

This module provides connection utilities including connection pooling
and context managers for database connections.

Replaces the previous DuckDB connection layer with psycopg for
TimescaleDB/PostgreSQL support.
"""

from __future__ import annotations

import atexit
import threading
import warnings
from contextlib import AbstractContextManager, closing, contextmanager, suppress
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from lseg_toolkit.timeseries.config import DatabaseConfig

if TYPE_CHECKING:
    from collections.abc import Generator

# Module-level connection pool (singleton) with thread-safe access
_pool: ConnectionPool[psycopg.Connection[dict[str, Any]]] | None = None
_pool_config: tuple[str, int, int] | None = None
_pool_lock = threading.Lock()


def get_pool(
    config: DatabaseConfig | None = None,
) -> ConnectionPool[psycopg.Connection[dict[str, Any]]]:
    """
    Get or create the connection pool (thread-safe).

    The pool is created as a singleton on first call. Subsequent calls
    return the same pool instance.

    Args:
        config: Database configuration. If not provided, loads from
                environment variables via DatabaseConfig.from_env().

    Returns:
        ConnectionPool instance for the configured database.

    Example:
        >>> pool = get_pool()
        >>> with pool.connection() as conn:
        ...     conn.execute("SELECT 1")
    """
    global _pool, _pool_config

    if config is None:
        config = DatabaseConfig.from_env()

    # Thread-safe pool creation
    with _pool_lock:
        # The DSN captures all connection parameters including credentials
        # and SSL mode. Never retain the caller's mutable config or log this key.
        snapshot = (config.dsn, config.pool_min_size, config.pool_max_size)
        if _pool is None or _pool_config != snapshot:
            if _pool is not None:
                with suppress(Exception):
                    _pool.close()

            _pool = ConnectionPool(
                snapshot[0],
                min_size=snapshot[1],
                max_size=snapshot[2],
                kwargs={"row_factory": dict_row},
                open=True,
            )
            _pool_config = snapshot

        assert _pool is not None
        return _pool


def close_pool() -> None:
    """
    Close the connection pool.

    Call this when shutting down the application to cleanly
    release all connections.
    """
    global _pool, _pool_config

    with _pool_lock:
        if _pool is not None:
            with suppress(Exception):
                _pool.close()
            _pool = None
            _pool_config = None


# An open pool delays interpreter exit by about 20 seconds on Python 3.13.
atexit.register(close_pool)


@contextmanager
def get_connection(
    dsn: str | None = None,
    config: DatabaseConfig | None = None,
    use_pool: bool = True,
    # Legacy parameter for backwards compatibility
    db_path: str | None = None,
) -> Generator[psycopg.Connection[dict[str, Any]]]:
    """
    Context manager for database connection.

    Provides a connection that automatically commits on success
    and rolls back on exception.

    Args:
        dsn: Direct connection string. If provided, creates a new
             connection instead of using the pool.
        config: Database configuration. Ignored if dsn is provided.
        use_pool: Whether to use connection pooling. Set to False
                  for one-off connections (migrations, scripts).
        db_path: DEPRECATED - Legacy parameter for DuckDB compatibility.
                 Ignored, uses PostgreSQL connection instead.

    Yields:
        Database connection with dict row factory.

    Example:
        >>> with get_connection() as conn:
        ...     result = conn.execute("SELECT * FROM instruments").fetchall()

        >>> # Direct connection (no pooling)
        >>> with get_connection(dsn="postgresql://...", use_pool=False) as conn:
        ...     conn.execute("CREATE TABLE ...")
    """
    # Handle legacy db_path parameter
    if db_path is not None:
        warnings.warn(
            "db_path parameter is deprecated. Connection now uses PostgreSQL via "
            "DatabaseConfig. Set TSDB_* environment variables instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        # Ignore db_path, use default PostgreSQL connection

    manager: AbstractContextManager[psycopg.Connection[dict[str, Any]]]
    if dsn is None and use_pool:
        manager = get_pool(config).connection()
    else:
        if dsn is None:
            dsn = (config or DatabaseConfig.from_env()).dsn
        manager = closing(psycopg.connect(dsn, row_factory=dict_row))

    with manager as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def init_db(config: DatabaseConfig | None = None) -> None:
    """
    Initialize the database schema.

    Creates all tables if they don't exist and configures
    TimescaleDB hypertables.

    Args:
        config: Database configuration.
    """
    from .pg_schema import init_schema

    with get_connection(config=config, use_pool=False) as conn:
        init_schema(conn)
