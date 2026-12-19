"""Load manually downloaded CME FedWatch probability exports."""

from __future__ import annotations

import re
from pathlib import Path

import pandas as pd

BUCKET_COLUMN_ALIASES = {
    "as_of_date": {"as_of_date", "date", "trade_date", "observation_date"},
    "meeting_date": {"meeting_date", "meeting", "fomc_meeting_date", "meeting_dt"},
    "rate_bucket": {"rate_bucket", "bucket", "target_range", "range"},
    "probability": {"probability", "prob", "pct", "percentage"},
}


def _canonical_column_name(column: str) -> str:
    if re.search(r"\d", column) and ("-" in column or "–" in column or "—" in column):
        return column.strip()
    normalized = column.strip().lower().replace(" ", "_")
    normalized = normalized.replace("%", "pct")
    normalized = re.sub(r"[^a-z0-9_]+", "_", normalized).strip("_")
    for canonical, aliases in BUCKET_COLUMN_ALIASES.items():
        if normalized in aliases:
            return canonical
    return normalized


def _normalize_bucket_label(label: str) -> str:
    cleaned = str(label).strip()
    cleaned = cleaned.replace("%", "").replace("Target Rate", "").strip()
    cleaned = cleaned.replace("to", "-").replace("–", "-").replace("—", "-")
    cleaned = re.sub(r"\s+", "", cleaned)

    match = re.fullmatch(r"(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)", cleaned)
    if not match:
        raise ValueError(f"Unsupported FedWatch bucket label: {label!r}")

    low = float(match.group(1))
    high = float(match.group(2))
    return f"{low:.2f}-{high:.2f}"


def _read_frame(path: str | Path, sheet_name: str | int | None = 0) -> pd.DataFrame:
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return pd.read_csv(path)
    if suffix in {".xls", ".xlsx"}:
        frame = pd.read_excel(path, sheet_name=sheet_name)
        if isinstance(frame, dict):
            if not frame:
                raise ValueError(f"No sheets found in FedWatch workbook: {path}")
            return next(iter(frame.values()))
        return frame
    raise ValueError(f"Unsupported FedWatch file type: {path.suffix}")


def normalize_fedwatch_frame(
    df: pd.DataFrame,
    *,
    meeting_date: str | None = None,
    probability_scale: str = "percent",
) -> pd.DataFrame:
    """
    Normalize a FedWatch export into a long probability frame.

    Supported input shapes:
    - long format with columns like date/meeting_date/rate_bucket/probability
    - wide format with one date column and many bucket columns
    """
    renamed = df.rename(
        columns={column: _canonical_column_name(column) for column in df.columns}
    )

    if {"as_of_date", "rate_bucket", "probability"}.issubset(renamed.columns):
        normalized = renamed.copy()
        if "meeting_date" not in normalized.columns:
            if meeting_date is None:
                raise ValueError(
                    "meeting_date is required when the FedWatch file omits it"
                )
            normalized["meeting_date"] = meeting_date
        normalized = normalized[
            ["as_of_date", "meeting_date", "rate_bucket", "probability"]
        ]
    else:
        as_of_candidates = [
            column for column in renamed.columns if column == "as_of_date"
        ]
        if len(as_of_candidates) != 1:
            raise ValueError(
                "Could not identify a single as_of_date column in FedWatch export"
            )
        as_of_column = as_of_candidates[0]
        if meeting_date is None and "meeting_date" not in renamed.columns:
            raise ValueError("meeting_date is required for wide FedWatch exports")

        id_columns = [as_of_column]
        if "meeting_date" in renamed.columns:
            id_columns.append("meeting_date")

        value_columns = [
            column for column in renamed.columns if column not in id_columns
        ]
        normalized = renamed.melt(
            id_vars=id_columns,
            value_vars=value_columns,
            var_name="rate_bucket",
            value_name="probability",
        )
        if "meeting_date" not in normalized.columns:
            normalized["meeting_date"] = meeting_date

    normalized = normalized.dropna(subset=["probability"]).copy()
    normalized["as_of_date"] = pd.to_datetime(normalized["as_of_date"]).dt.date
    normalized["meeting_date"] = pd.to_datetime(normalized["meeting_date"]).dt.date
    normalized["rate_bucket"] = normalized["rate_bucket"].map(_normalize_bucket_label)
    if probability_scale not in {"decimal", "percent"}:
        raise ValueError("probability_scale must be 'percent' or 'decimal'")
    values = normalized["probability"].astype("string").str.strip()
    percent = values.str.endswith("%") | (probability_scale == "percent")
    probabilities = pd.to_numeric(
        values.str.removesuffix("%").str.strip(), errors="coerce"
    ).astype(float)
    normalized["probability"] = probabilities.where(~percent, probabilities / 100.0)

    normalized = normalized[
        (normalized["probability"] >= 0.0) & (normalized["probability"] <= 1.0)
    ].copy()
    return normalized.sort_values(
        ["meeting_date", "as_of_date", "rate_bucket"]
    ).reset_index(drop=True)


def load_fedwatch_probabilities(
    path: str | Path,
    *,
    meeting_date: str | None = None,
    probability_scale: str = "percent",
    sheet_name: str | int | None = 0,
) -> pd.DataFrame:
    """Load and normalize a FedWatch CSV/XLS/XLSX export."""
    df = _read_frame(path, sheet_name=sheet_name)
    return normalize_fedwatch_frame(
        df,
        meeting_date=meeting_date,
        probability_scale=probability_scale,
    )


def build_distribution(
    df: pd.DataFrame,
    *,
    meeting_date: str | None = None,
    as_of_date: str | None = None,
) -> dict[str, float]:
    """Use one meeting and the latest complete snapshot, allowing rounding.

    An explicit observation must itself be complete. Ambiguous meetings
    require a meeting_date instead of selecting an unrelated contract.
    """
    working = df.dropna(subset=["meeting_date", "as_of_date"])
    if meeting_date is not None:
        working = working[working["meeting_date"] == pd.Timestamp(meeting_date).date()]
    if as_of_date is not None:
        working = working[working["as_of_date"] == pd.Timestamp(as_of_date).date()]
    if working.empty:
        return {}
    if working["meeting_date"].nunique() != 1:
        raise ValueError("Specify meeting_date for a multi-meeting FedWatch export")

    snapshots = working.drop_duplicates(["as_of_date", "rate_bucket"], keep="last")
    totals = snapshots.groupby("as_of_date")["probability"].sum()
    complete = totals[totals.between(0.995 - 1e-9, 1.005 + 1e-9)]
    if complete.empty:
        return {}
    latest = complete.index.max()
    rows = snapshots[snapshots["as_of_date"] == latest]
    return {
        row.rate_bucket: float(row.probability) / float(complete[latest])
        for row in rows.itertuples()
    }
