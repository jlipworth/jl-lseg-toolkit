"""Stream normalized time series through transaction-local PostgreSQL COPY staging."""

from __future__ import annotations

import io
import os
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import chain, repeat
from typing import Any

import pandas as pd
import psycopg
from psycopg import sql

from lseg_toolkit.exceptions import StorageError
from lseg_toolkit.timeseries.enums import DataShape, Granularity

from .field_mapping import FieldMapper
from .types import SHAPES, ShapeSpec

# Default batch size for COPY operations (matches DatabaseConfig)
DEFAULT_BATCH_SIZE = 50_000


@dataclass
class SaveContext:
    """
    Context for saving time series data.

    Encapsulates all parameters needed for save operations, providing
    cleaner function signatures and easier testing.

    Example:
        >>> ctx = SaveContext.for_instrument(conn, instrument_id)
        >>> save_timeseries(conn, ctx.instrument_id, df, ctx.granularity, data_shape=ctx.data_shape)
    """

    instrument_id: int
    granularity: Granularity
    data_shape: DataShape
    source_contract: str | None = None
    adjustment_factor: float = 1.0

    @classmethod
    def for_instrument(
        cls,
        conn: psycopg.Connection[dict[str, Any]],
        instrument_id: int,
        granularity: Granularity = Granularity.DAILY,
        data_shape: DataShape | None = None,
        **kwargs,
    ) -> SaveContext:
        """
        Look up the shape only if the caller has not already resolved it.

        Args:
            conn: Database connection.
            instrument_id: Instrument ID.
            granularity: Data granularity.
            data_shape: Optional known data shape.
            **kwargs: Additional context fields (source_contract, adjustment_factor).

        Returns:
            SaveContext with a validated shape and granularity.
        """
        if data_shape is None:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT data_shape FROM instruments WHERE id = %s", [instrument_id]
                )
                result = cur.fetchone()
            data_shape = DataShape(result["data_shape"]) if result else DataShape.OHLCV
        SHAPES[data_shape].validate(granularity)
        return cls(
            instrument_id=instrument_id,
            granularity=granularity,
            data_shape=data_shape,
            **kwargs,
        )


def _format_copy_value(value: Any) -> str:
    """Escape PostgreSQL text COPY control characters after testing for SQL NULL."""
    if value is None or pd.isna(value):
        return r"\N"
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return "t" if value else "f"
    if isinstance(value, str):
        return (
            value.replace("\\", "\\\\")
            .replace("\t", "\\t")
            .replace("\n", "\\n")
            .replace("\r", "\\r")
        )
    return str(value)


def _copy_batches(
    frame: pd.DataFrame, ctx: SaveContext, spec: ShapeSpec, size: int
) -> Iterator[io.StringIO]:
    """Serialize only present fields per row and preformat constant columns once."""
    defaults = {
        "instrument_id": ctx.instrument_id,
        "granularity": ctx.granularity.value,
        "source_contract": ctx.source_contract,
        "adjustment_factor": ctx.adjustment_factor,
    }
    for start in range(0, len(frame), size):
        batch = frame.iloc[start : start + size]
        index = pd.DatetimeIndex(batch.index)
        times = index.date if spec.time_key == "date" else index.to_pydatetime()
        columns: list[Iterator[str]] = []
        for name in spec.columns:
            if name == spec.time_key:
                columns.append(map(_format_copy_value, times))
            elif name in batch:
                columns.append(map(_format_copy_value, batch[name]))
            else:
                columns.append(
                    repeat(_format_copy_value(defaults.get(name)), len(batch))
                )
        buffer = io.StringIO()
        for row in zip(*columns, strict=True):
            buffer.write("\t".join(row) + "\n")
        yield buffer


def _copy_with_upsert(
    conn: psycopg.Connection[dict[str, Any]],
    table: str,
    columns: Sequence[str],
    buffer: io.StringIO | Iterator[io.StringIO],
    conflict_columns: Sequence[str],
    *,
    upsert: bool = True,
) -> int:
    """Stream batches into one temporary table and merge in a single transaction."""
    chunks = iter((buffer,)) if isinstance(buffer, io.StringIO) else buffer
    first = next(chunks, None)
    if first is None or not first.getvalue():
        return 0
    staging = sql.Identifier("pg_temp", f"_staging_{table}")
    target = sql.Identifier(table)
    names = sql.SQL(", ").join(map(sql.Identifier, columns))
    keys = sql.SQL(", ").join(map(sql.Identifier, conflict_columns))
    updates = [
        sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(c))
        for c in columns
        if c not in conflict_columns
    ]
    action: sql.Composable = sql.SQL("DO NOTHING")
    if upsert and updates:
        action = sql.SQL("DO UPDATE SET ") + sql.SQL(", ").join(updates)

    row_count = 0
    with conn.transaction(), conn.cursor() as cur:
        # Refresh schema and never drop or reuse an old public staging table.
        cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(staging))
        cur.execute(
            sql.SQL(
                "CREATE TEMP TABLE {} (LIKE {} INCLUDING DEFAULTS) ON COMMIT DROP"
            ).format(staging, target)
        )
        with cur.copy(
            sql.SQL("COPY {} ({}) FROM STDIN").format(staging, names)
        ) as copy:
            for chunk in chain((first,), chunks):
                content = chunk.getvalue()
                copy.write(content)
                row_count += content.count("\n")
        cur.execute(
            sql.SQL("INSERT INTO {} ({}) SELECT {} FROM {} ON CONFLICT ({}) {}").format(
                target, names, names, staging, keys, action
            )
        )
        if not upsert and isinstance(cur.rowcount, int) and cur.rowcount >= 0:
            return cur.rowcount
    return row_count


def save_timeseries(
    conn: psycopg.Connection[dict[str, Any]],
    instrument_id: int,
    data: pd.DataFrame,
    granularity: Granularity = Granularity.DAILY,
    source_contract: str | None = None,
    adjustment_factor: float = 1.0,
    data_shape: DataShape | None = None,
    upsert: bool = True,
) -> int:
    """Write observations, keeping the last writable row per normalized key.

    Specify data_shape to avoid an instrument lookup. With upsert=False only
    newly inserted rows are counted. The caller owns the outer transaction.
    """
    if data_shape is not None:
        SHAPES[data_shape].validate(granularity)
    if data.empty:
        return 0
    try:
        ctx = SaveContext.for_instrument(
            conn,
            instrument_id,
            granularity,
            data_shape=data_shape,
            source_contract=source_contract,
            adjustment_factor=adjustment_factor,
        )
        spec = SHAPES[ctx.data_shape]
        frame = FieldMapper.writable_frame(data, ctx.data_shape)
        if frame.empty:
            return 0
        size = int(os.getenv("TSDB_BATCH_SIZE", DEFAULT_BATCH_SIZE))
        if size < 1:
            raise ValueError("TSDB_BATCH_SIZE must be positive")
        chunks = _copy_batches(frame, ctx, spec, size)
        buffer = next(chunks) if len(frame) <= size else chunks
        if upsert:
            return _copy_with_upsert(conn, spec.table, spec.columns, buffer, spec.keys)
        return _copy_with_upsert(
            conn, spec.table, spec.columns, buffer, spec.keys, upsert=False
        )
    except psycopg.Error as e:
        raise StorageError(f"Failed to save time series: {e}") from e
