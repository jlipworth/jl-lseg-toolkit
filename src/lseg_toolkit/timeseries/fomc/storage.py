"""
FOMC data storage operations for PostgreSQL/TimescaleDB.
"""

from __future__ import annotations

import logging
from datetime import date

from psycopg.rows import dict_row

from lseg_toolkit.timeseries._meetings import storage
from lseg_toolkit.timeseries.fomc.models import FOMCMeeting

logger = logging.getLogger(__name__)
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
    from lseg_toolkit.timeseries.fomc.fetcher import fetch_fomc_meetings

    meetings = fetch_fomc_meetings(
        api_key=api_key,
        allow_missing_rate_history=allow_missing_rate_history,
    )
    count = upsert_fomc_meetings(conn, meetings)
    logger.info("Upserted %d FOMC meetings", count)
    return count


def get_fomc_meetings(
    conn: storage.Connection,
    start_date: date | None = None,
    end_date: date | None = None,
    decision: str | None = None,
) -> list[dict]:
    """Query FOMC meetings from the database."""
    return storage.get_meetings(conn, _TABLE, start_date, end_date, decision)


def get_fomc_meeting_by_date(
    conn: storage.Connection,
    meeting_date: date,
) -> dict | None:
    """Get a single FOMC meeting by date."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT * FROM fomc_meetings WHERE meeting_date = %s",
            (meeting_date,),
        )
        return cur.fetchone()


def get_next_fomc_meeting(conn: storage.Connection) -> dict | None:
    """Get the next upcoming FOMC meeting."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT * FROM fomc_meetings
            WHERE meeting_date > CURRENT_DATE
            ORDER BY meeting_date ASC
            LIMIT 1
            """
        )
        return cur.fetchone()


def get_meeting_count(conn: storage.Connection) -> int:
    """Get total count of FOMC meetings in database."""
    return storage.get_count(conn, _TABLE)


def get_meeting_date_range(
    conn: storage.Connection,
) -> tuple[date | None, date | None]:
    """Get earliest and latest meeting dates in database."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT
                MIN(meeting_date) AS earliest_meeting_date,
                MAX(meeting_date) AS latest_meeting_date
            FROM fomc_meetings
            """
        )
        result = cur.fetchone()
        if not result:
            return (None, None)
        return (result["earliest_meeting_date"], result["latest_meeting_date"])
