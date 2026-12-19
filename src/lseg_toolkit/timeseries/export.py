"""
Parquet export layer for time series data.

Provides functions to export time series data and metadata to Parquet
format for C++/Rust interoperability.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Generator, Iterator
from contextlib import closing, contextmanager
from datetime import date
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pandas as pd
import psycopg
import pyarrow as pa
import pyarrow.parquet as pq

from lseg_toolkit.exceptions import StorageError
from lseg_toolkit.timeseries.config import DatabaseConfig
from lseg_toolkit.timeseries.enums import AssetClass, DataShape, Granularity
from lseg_toolkit.timeseries.storage import (
    get_connection,
    get_data_shape,
    get_instrument,
    get_instruments,
    load_timeseries,
)
from lseg_toolkit.timeseries.storage.queries import Queries
from lseg_toolkit.timeseries.storage.types import SHAPES

_DEFAULT_CHUNK_SIZE = 50_000

# Every numeric timeseries column in PostgreSQL is DOUBLE PRECISION.
_FIELD_TYPES = {name: pa.float64() for spec in SHAPES.values() for name in spec.fields}
_FIELD_TYPES.update(
    {
        "session_date": pa.date32(),
        "source_contract": pa.string(),
        "reference_rate": pa.string(),
        "side": pa.string(),
        "date": pa.date32(),
        "timestamp": pa.timestamp("us"),
    }
)


def _schema(columns: list[str]) -> pa.Schema:
    return pa.schema([pa.field(name, _FIELD_TYPES[name]) for name in columns])


OHLCV_DAILY_SCHEMA = _schema(["date", *SHAPES[DataShape.OHLCV].fields])
OHLCV_INTRADAY_SCHEMA = _schema(["timestamp", *SHAPES[DataShape.OHLCV].fields])

# Instrument metadata schema
INSTRUMENT_SCHEMA = pa.schema(
    [
        pa.field("id", pa.int32()),
        pa.field("symbol", pa.string()),
        pa.field("name", pa.string()),
        pa.field("asset_class", pa.string()),
        pa.field("lseg_ric", pa.string()),
    ]
)

# Roll events schema
ROLL_EVENTS_SCHEMA = pa.schema(
    [
        pa.field("symbol", pa.string()),
        pa.field("roll_date", pa.date32()),
        pa.field("from_contract", pa.string()),
        pa.field("to_contract", pa.string()),
        pa.field("from_price", pa.float64()),
        pa.field("to_price", pa.float64()),
        pa.field("price_gap", pa.float64()),
        pa.field("adjustment_factor", pa.float64()),
        pa.field("roll_method", pa.string()),
    ]
)


# =============================================================================
# Export Functions
# =============================================================================


def export_to_parquet(
    db_path: str | None = None,
    output_dir: str = "data/parquet",
    symbol: str | None = None,
    asset_class: AssetClass | None = None,
    granularity: Granularity = Granularity.DAILY,
    start_date: date | None = None,
    end_date: date | None = None,
    partition_by_year: bool = True,
    *,
    config: DatabaseConfig | None = None,
    chunk_size: int | None = None,
) -> list[Path]:
    """
    Export time series data to Parquet files.

    Args:
        db_path: Deprecated legacy path (ignored); use config or environment.
        config: PostgreSQL configuration; defaults to environment.
        output_dir: Directory for Parquet output.
        symbol: Optional symbol to export (exports all if None).
        asset_class: Optional asset class filter.
        granularity: Data granularity.
        start_date: Optional start date filter.
        end_date: Optional end date filter.
        partition_by_year: Whether to partition by year.
        chunk_size: Rows per server fetch (default 50,000 on PostgreSQL).
            Set explicitly to stream from a compatible cursor adapter.

    Returns:
        List of created Parquet file paths.

    Raises:
        StorageError: If export fails.
    """
    if chunk_size is not None and chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    exported_files: list[Path] = []

    with get_connection(config=config, db_path=db_path) as conn:
        # Get instruments to export
        instruments: list[dict] = []
        if symbol:
            inst = get_instrument(conn, symbol)
            if inst is None:
                raise StorageError(f"Instrument not found: {symbol}")
            instruments = [inst]
        else:
            instruments = get_instruments(conn, asset_class)

        for inst in instruments:
            try:
                files = _export_instrument(
                    conn,
                    inst,
                    output_path,
                    granularity,
                    start_date,
                    end_date,
                    partition_by_year,
                    chunk_size=chunk_size,
                )
                exported_files.extend(files)
            except Exception as e:
                raise StorageError(f"Failed to export {inst['symbol']}: {e}") from e

    return exported_files


def _export_instrument(
    conn: psycopg.Connection[dict[str, Any]],
    instrument: dict,
    output_path: Path,
    granularity: Granularity,
    start_date: date | None,
    end_date: date | None,
    partition_by_year: bool,
    *,
    chunk_size: int | None = None,
) -> list[Path]:
    """Export a single instrument to Parquet."""
    symbol = quote(str(instrument["symbol"]), safe="")
    if symbol in {".", ".."}:
        symbol = symbol.replace(".", "%2E")
    asset_class = AssetClass(instrument["asset_class"])

    shape = DataShape(instrument.get("data_shape") or get_data_shape(asset_class))
    if shape == DataShape.FIXING and granularity != Granularity.DAILY:
        return []
    # Build output path
    granularity_dir = "daily" if granularity == Granularity.DAILY else "intraday"
    base_path = output_path / granularity_dir / asset_class.value
    if granularity != Granularity.DAILY:
        # Different bar sizes must not overwrite one another.
        base_path = base_path / granularity.value

    batches = _observation_batches(
        conn, instrument, shape, granularity, start_date, end_date, chunk_size
    )
    yearly = partition_by_year and granularity == Granularity.DAILY
    exported = []
    # The query is ordered by time. Keep a single writer open across batches
    # until the next UTC year begins or the cursor is exhausted.
    with closing(batches):
        parts = _partitions(batches, yearly)
        for year, group in groupby(parts, key=itemgetter(0)):
            directory = base_path if year is None else base_path / f"year={year}"
            path = directory / f"{symbol}.parquet"
            tables = (_arrow_table(frame, granularity) for _, frame in group)
            first = next(tables)
            with _atomic_writer(path, first.schema) as writer:
                writer.write_table(first)
                del first
                for table in tables:
                    writer.write_table(table)
            exported.append(path)
    return exported


def _observation_batches(
    conn: psycopg.Connection[dict[str, Any]],
    instrument: dict,
    shape: DataShape,
    granularity: Granularity,
    start_date: date | None,
    end_date: date | None,
    chunk_size: int | None,
) -> Generator[pd.DataFrame]:
    """Use a server cursor so libpq never buffers the full result."""
    if instrument.get("id") is None or (
        chunk_size is None and not isinstance(conn, psycopg.Connection)
    ):
        # Legacy symbol-only callers and adapters without named cursors.
        frame = load_timeseries(
            conn,
            instrument["symbol"],
            start_date,
            end_date,
            granularity,
            data_shape=shape,
            instrument_id=instrument.get("id"),
        )
        if not frame.empty:
            yield frame.sort_index()
        return

    spec = SHAPES[shape]
    query, params = Queries.observations(
        shape,
        instrument["id"],
        granularity,
        start_date,
        end_date,
        timestamps_only=False,
    )
    with conn.cursor(name=f"parquet_{uuid4().hex}") as cur:
        cur.execute(query, params)
        while rows := cur.fetchmany(chunk_size or _DEFAULT_CHUNK_SIZE):
            yield pd.DataFrame.from_records(
                rows, columns=[spec.time_key, *spec.fields], index=spec.time_key
            )


def _partitions(
    batches: Iterator[pd.DataFrame], yearly: bool
) -> Iterator[tuple[int | None, pd.DataFrame]]:
    for frame in batches:
        if yearly:
            yield from frame.groupby(pd.to_datetime(frame.index, utc=True).year)
        else:
            yield None, frame


def _write_parquet(df: pd.DataFrame, file_path: Path, granularity: Granularity) -> None:
    """Write a single in-memory frame with the same schema as streamed batches."""
    _atomic_write(_arrow_table(df, granularity), file_path)


def _arrow_table(df: pd.DataFrame, granularity: Granularity) -> pa.Table:
    # Preserve every data shape (quotes/rates/bonds as well as OHLCV).
    # Normalize the time key rather than dropping an unnamed intraday index.
    df = df.copy(deep=False)
    time_column = "date" if granularity == Granularity.DAILY else "timestamp"
    timestamps = pd.to_datetime(df.index, utc=True)
    df.index = (
        timestamps.date
        if granularity == Granularity.DAILY
        else timestamps.tz_localize(None)
    )
    df.index.name = time_column
    df = df.reset_index()
    # Cast even all-null columns, retaining extra user fields when present.
    if all(column in _FIELD_TYPES for column in df):
        schema = _schema(list(df.columns))
    else:
        inferred = pa.Schema.from_pandas(df, preserve_index=False)
        schema = pa.schema(
            [pa.field(f.name, _FIELD_TYPES.get(f.name, f.type)) for f in inferred]
        )
    return pa.Table.from_pandas(df, schema=schema, preserve_index=False)


@contextmanager
def _atomic_target(file_path: Path) -> Iterator[str]:
    """Publish only after the writer has closed successfully."""
    file_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=file_path.parent, suffix=".parquet.tmp")
    os.close(fd)
    try:
        yield temporary
        os.replace(temporary, file_path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def _atomic_writer(path: Path, schema: pa.Schema) -> Iterator[pq.ParquetWriter]:
    with (
        _atomic_target(path) as temporary,
        pq.ParquetWriter(
            temporary, schema, compression="snappy", coerce_timestamps="us"
        ) as writer,
    ):
        yield writer


def _atomic_write(table: pa.Table, file_path: Path) -> None:
    with _atomic_target(file_path) as temporary:
        pq.write_table(
            table,
            temporary,
            compression="snappy",
            use_dictionary=True,
            write_statistics=True,
            coerce_timestamps="us",
        )


def export_metadata(
    db_path: str | None = None,
    output_dir: str = "data/parquet",
    *,
    config: DatabaseConfig | None = None,
) -> dict[str, Path]:
    """
    Export metadata tables to Parquet.

    Args:
        db_path: Deprecated legacy path (ignored); use config or environment.
        config: PostgreSQL configuration; defaults to environment.
        output_dir: Directory for Parquet output.

    Returns:
        Dict mapping table name to file path.

    Raises:
        StorageError: If export fails.
    """
    output_path = Path(output_dir) / "metadata"
    output_path.mkdir(parents=True, exist_ok=True)

    paths = {
        "instruments": output_path / "instruments.parquet",
        "roll_events": output_path / "roll_events.parquet",
    }
    with get_connection(config=config, db_path=db_path) as conn:
        _export_instruments_metadata(conn, paths["instruments"])
        _export_roll_events_metadata(conn, paths["roll_events"])
    return paths


def _export_metadata_query(
    conn: psycopg.Connection[dict[str, Any]], path: Path, schema: pa.Schema, query: str
) -> None:
    with conn.cursor(name=f"parquet_{uuid4().hex}") as cur:
        cur.execute(query)
        rows = cur.fetchmany(_DEFAULT_CHUNK_SIZE)
        if not len(rows):
            _atomic_write(schema.empty_table(), path)
            return
        with _atomic_writer(path, schema) as writer:
            while rows:
                writer.write_table(pa.Table.from_pylist(rows, schema=schema))
                rows = cur.fetchmany(_DEFAULT_CHUNK_SIZE)


def _export_instruments_metadata(
    conn: psycopg.Connection[dict[str, Any]], file_path: Path
) -> None:
    """Export instruments table to Parquet."""
    _export_metadata_query(
        conn,
        file_path,
        INSTRUMENT_SCHEMA,
        "SELECT id, symbol, name, asset_class, lseg_ric "
        "FROM instruments ORDER BY symbol",
    )


def _export_roll_events_metadata(
    conn: psycopg.Connection[dict[str, Any]], file_path: Path
) -> None:
    """Export roll events with symbol join to Parquet."""
    _export_metadata_query(
        conn,
        file_path,
        ROLL_EVENTS_SCHEMA,
        """
        SELECT i.symbol, r.roll_date, r.from_contract, r.to_contract,
               r.from_price, r.to_price, r.price_gap, r.adjustment_factor,
               r.roll_method
        FROM roll_events r
        JOIN instruments i ON r.continuous_id = i.id
        ORDER BY i.symbol, r.roll_date
        """,
    )


def export_symbol(
    db_path: str | None,
    symbol: str,
    output_dir: str = "data/parquet",
    granularity: Granularity = Granularity.DAILY,
    *,
    config: DatabaseConfig | None = None,
) -> Path:
    """
    Export a single symbol to Parquet (no partitioning).

    Args:
        db_path: Deprecated legacy path (ignored); use config or environment.
        config: PostgreSQL configuration; defaults to environment.
        symbol: Symbol to export.
        output_dir: Output directory.
        granularity: Data granularity.

    Returns:
        Path to created Parquet file.

    Raises:
        StorageError: If export fails or symbol not found.
    """
    files = export_to_parquet(
        db_path,
        output_dir,
        symbol=symbol,
        granularity=granularity,
        partition_by_year=False,
        config=config,
    )
    if not files:
        raise StorageError(f"No data to export for {symbol}")
    return files[0]


def export_all(
    db_path: str | None = None,
    output_dir: str = "data/parquet",
    *,
    config: DatabaseConfig | None = None,
) -> dict[str, list[Path]]:
    """
    Export all data and metadata to Parquet.

    Args:
        db_path: Deprecated legacy path (ignored); use config or environment.
        config: PostgreSQL configuration; defaults to environment.
        output_dir: Output directory.

    Returns:
        Dict with 'data' and 'metadata' keys containing file lists.
    """
    data_files = export_to_parquet(db_path, output_dir, config=config)
    metadata = export_metadata(db_path, output_dir, config=config)
    return {"data": data_files, "metadata": list(metadata.values())}
