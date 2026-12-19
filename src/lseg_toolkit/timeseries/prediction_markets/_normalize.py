"""Normalize provider timestamps and FOMC meeting keys."""

from collections.abc import Iterable
from datetime import UTC, date, datetime


def parse_timestamp(value: object) -> datetime | None:
    """Read Unix seconds, ISO strings or datetimes, preserving aware offsets.

    Naive values represent UTC. Eight-digit compact ISO dates (e.g. ``20250129``)
    are parsed as calendar dates before falling back to Unix epoch seconds.
    """
    if isinstance(value, str):
        if not value:
            return None
        if value.isdigit():
            if len(value) == 8:
                try:
                    parsed = datetime.fromisoformat(value)
                except ValueError:
                    parsed = datetime.fromtimestamp(int(value), tz=UTC)
            else:
                parsed = datetime.fromtimestamp(int(value), tz=UTC)
        else:
            parsed = datetime.fromisoformat(value)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        parsed = datetime.fromtimestamp(value, tz=UTC)
    elif isinstance(value, datetime):
        parsed = value
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def parse_utc_timestamp(value: object) -> datetime | None:
    """Read Unix seconds, ISO strings or datetimes and convert to UTC."""
    parsed = parse_timestamp(value)
    return parsed.astimezone(UTC) if parsed is not None else None


def fomc_meeting_ids(rows: Iterable[dict]) -> dict[date, int]:
    """Index complete meeting records by decision date."""
    return {
        row["meeting_date"]: row["id"]
        for row in rows
        if row.get("meeting_date") is not None and row.get("id") is not None
    }
