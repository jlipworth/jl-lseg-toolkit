"""
Common SQL query patterns for storage operations.

This module provides reusable query builders to reduce SQL duplication
across the storage layer.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from functools import cache

from lseg_toolkit.timeseries.enums import DataShape, Granularity

from .types import SHAPES


class Queries:
    """Common SQL query patterns."""

    @staticmethod
    @cache
    def _source(shape: DataShape) -> str:
        spec = SHAPES[shape]
        predicates = " AND ".join(
            f"{key} = %s" for key in spec.keys if key != spec.time_key
        )
        return f"FROM {spec.table} WHERE {predicates}"

    @staticmethod
    @cache
    def _observation_select(shape: DataShape, timestamps_only: bool) -> str:
        spec = SHAPES[shape]
        columns = (spec.time_key,) if timestamps_only else (spec.time_key, *spec.fields)
        return f"SELECT {', '.join(columns)} {Queries._source(shape)}"

    @staticmethod
    def observations(
        shape: DataShape,
        instrument_id: int,
        granularity: Granularity,
        start: date | None,
        end: date | None,
        *,
        timestamps_only: bool,
    ) -> tuple[str, list]:
        spec = SHAPES[shape]
        spec.validate(granularity)
        key = spec.time_key
        query = Queries._observation_select(shape, timestamps_only)
        params: list = [instrument_id]
        if "granularity" in spec.keys:
            params.append(granularity.value)
        for day, operator, bound in ((start, ">=", time.min), (end, "<=", time.max)):
            if day is not None:
                query += f" AND {key} {operator} %s"
                params.append(
                    day if key == "date" else datetime.combine(day, bound, UTC)
                )
        return query + f" ORDER BY {key} ASC", params

    @staticmethod
    def get_date_range(data_shape: DataShape, granularity: str | None = None) -> str:
        spec = SHAPES[data_shape]
        if granularity is not None:
            spec.validate(Granularity(granularity))

        def aggregate(fn: str) -> str:
            value = f"{fn}({spec.time_key})"
            if spec.time_key == "ts":
                value = f"({value} AT TIME ZONE 'UTC')::date"
            return f"{value} AS {fn.lower()}"

        bounds = ", ".join(map(aggregate, ("MIN", "MAX")))
        return f"SELECT {bounds} {Queries._source(data_shape)}"
