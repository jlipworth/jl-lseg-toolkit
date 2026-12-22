"""ECB data storage operations for PostgreSQL/TimescaleDB."""

from __future__ import annotations

from datetime import date

from lseg_toolkit.timeseries._meetings import storage
from lseg_toolkit.timeseries.ecb.models import ECBMeeting

_TABLE = "ecb_meetings"


def upsert_ecb_meeting(conn: storage.Connection, meeting: ECBMeeting) -> int:
    return storage.upsert_one(conn, _TABLE, meeting)


def upsert_ecb_meetings(conn: storage.Connection, meetings: list[ECBMeeting]) -> int:
    return storage.upsert_many(conn, _TABLE, meetings)


def sync_ecb_meetings(
    conn: storage.Connection,
    api_key: str | None = None,
    allow_missing_rate_history: bool = True,
) -> int:
    """Fetch ECB meetings and upsert them into PostgreSQL."""
    from lseg_toolkit.timeseries.ecb.fetcher import ECB_SOURCE, fetch_ecb_meetings

    return storage.sync_meetings(
        conn,
        _TABLE,
        lambda known: fetch_ecb_meetings(
            api_key=api_key,
            allow_missing_rate_history=allow_missing_rate_history,
            known_dates=known,
        ),
        "ECB",
        source=ECB_SOURCE,
        misdated_source="fred+ecb_calendar",
    )


def get_ecb_meetings(
    conn: storage.Connection,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[dict]:
    return storage.get_meetings(conn, _TABLE, start_date, end_date)


def get_meeting_count(conn: storage.Connection) -> int:
    return storage.get_count(conn, _TABLE)
