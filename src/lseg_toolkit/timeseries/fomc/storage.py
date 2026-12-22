"""
FOMC data storage operations for PostgreSQL/TimescaleDB.
"""

from __future__ import annotations

from datetime import date

from lseg_toolkit.timeseries._meetings import storage
from lseg_toolkit.timeseries.fomc.models import FOMCMeeting

_TABLE = "fomc_meetings"


def upsert_fomc_meeting(conn: storage.Connection, meeting: FOMCMeeting) -> int:
    """Insert or update a single FOMC meeting record."""
    return storage.upsert_one(conn, _TABLE, meeting)


def upsert_fomc_meetings(
    conn: storage.Connection,
    meetings: list[FOMCMeeting],
) -> int:
    """Insert or update multiple FOMC meeting records."""
    return storage.upsert_many(conn, _TABLE, meetings)


def sync_fomc_meetings(
    conn: storage.Connection,
    api_key: str | None = None,
    allow_missing_rate_history: bool = True,
) -> int:
    """Fetch FOMC meetings and upsert them into PostgreSQL."""
    from lseg_toolkit.timeseries.fomc.fetcher import FOMC_SOURCE, fetch_fomc_meetings

    return storage.sync_meetings(
        conn,
        _TABLE,
        lambda known: fetch_fomc_meetings(
            api_key=api_key,
            allow_missing_rate_history=allow_missing_rate_history,
            known_dates=known,
        ),
        "FOMC",
        source=FOMC_SOURCE,
    )


def get_fomc_meetings(
    conn: storage.Connection,
    start_date: date | None = None,
    end_date: date | None = None,
    decision: str | None = None,
) -> list[dict]:
    """Query FOMC meetings from the database."""
    return storage.get_meetings(conn, _TABLE, start_date, end_date, decision)


def get_meeting_count(conn: storage.Connection) -> int:
    """Get total count of FOMC meetings in database."""
    return storage.get_count(conn, _TABLE)
