"""
Normalization helpers for Bloomberg responses.
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import pandas as pd

from lseg_toolkit.exceptions import ConfigurationError

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence


def normalize_reference_rows(
    rows: Iterable[dict[str, Any]],
    field_names: Sequence[str],
) -> pd.DataFrame:
    """Normalize Bloomberg reference-data rows into a stable DataFrame."""
    return pd.DataFrame.from_records(
        rows, columns=["security", *field_names, "_security_error"]
    )


def normalize_historical_rows(
    rows: Iterable[dict[str, Any]],
    field_names: Sequence[str],
) -> pd.DataFrame:
    """Normalize Bloomberg historical-data rows into a stable DataFrame."""
    df = pd.DataFrame.from_records(
        rows, columns=["date", "security", *field_names, "_security_error"]
    )
    return df.sort_values(["date", "security"], ignore_index=True)


def supported_values(
    values: Sequence[str] | None,
    supported: Sequence[str],
    instrument: str,
    dimension: str,
) -> list[str]:
    """Validate a requested subset, preserving caller order."""
    if values is None:
        return list(supported)
    normalized = [value.upper() for value in values]
    invalid = [value for value in normalized if value not in supported]
    if invalid:
        raise ConfigurationError(
            f"Unsupported {instrument} {dimension}(s): {', '.join(invalid)}. Valid {dimension}s: {', '.join(supported)}."
        )
    return normalized


def rank_rows(df: pd.DataFrame, **orders: Sequence[str]) -> pd.DataFrame:
    """Order by date, then configured ranks, preserving string column types."""
    columns = ["date"] if "date" in df else []
    columns.extend(orders)

    def rank(series: pd.Series) -> pd.Series:
        if series.name not in orders:
            return series
        return series.map(
            {value: i for i, value in enumerate(orders[str(series.name)])}
        )

    return df.sort_values(columns, key=rank, ignore_index=True)


def add_extraction_metadata(
    df: pd.DataFrame,
    extraction_date: date | None = None,
) -> pd.DataFrame:
    """Add a stable extraction date column."""
    if extraction_date is None:
        extraction_date = date.today()

    result = df.copy()
    result["extract_date"] = extraction_date.isoformat()
    return result


def normalize_prices(
    df: pd.DataFrame, value_column: str, *, historical: bool
) -> pd.DataFrame:
    """Standardize Bloomberg fields and date-stamp snapshots."""
    result = df.rename(
        columns={
            "security": "ticker",
            "PX_LAST": value_column,
            "NAME": "name",
            "LAST_UPDATE": "last_update",
        }
    )
    return result if historical else add_extraction_metadata(result)
