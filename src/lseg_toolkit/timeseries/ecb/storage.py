"""ECB data storage operations for PostgreSQL/TimescaleDB."""

from __future__ import annotations

import logging
from datetime import date

from lseg_toolkit.timeseries._meetings import storage
from lseg_toolkit.timeseries.ecb.models import ECBMeeting

logger = logging.getLogger(__name__)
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
    from lseg_toolkit.timeseries.ecb.fetcher import fetch_ecb_meetings

    meetings = fetch_ecb_meetings(
        api_key=api_key,
        allow_missing_rate_history=allow_missing_rate_history,
    )
    count = upsert_ecb_meetings(conn, meetings)
    logger.info("Upserted %d ECB meetings", count)
    return count


def get_ecb_meetings(
    conn: storage.Connection,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[dict]:
    return storage.get_meetings(conn, _TABLE, start_date, end_date)


def get_meeting_count(conn: storage.Connection) -> int:
    return storage.get_count(conn, _TABLE)
