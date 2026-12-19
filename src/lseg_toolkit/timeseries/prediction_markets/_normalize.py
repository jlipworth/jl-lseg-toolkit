"""Normalize provider timestamps and FOMC meeting keys."""

from collections.abc import Iterable
from datetime import UTC, date, datetime


def parse_utc_timestamp(value: object) -> datetime | None:
    """Read Unix seconds, ISO strings or datetimes. Naive values represent UTC."""
    if isinstance(value, str):
        if not value:
            return None
        value = int(value) if value.isdigit() else datetime.fromisoformat(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, tz=UTC)
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def fomc_meeting_ids(rows: Iterable[dict]) -> dict[date, int]:
    """Index complete meeting records by decision date."""
    return {
        row["meeting_date"]: row["id"]
        for row in rows
        if row.get("meeting_date") is not None and row.get("id") is not None
    }
