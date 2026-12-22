"""BoC data storage operations for PostgreSQL/TimescaleDB."""

from __future__ import annotations

from datetime import date

from lseg_toolkit.timeseries._meetings import storage
from lseg_toolkit.timeseries.boc.models import BoCMeeting

_TABLE = "boc_meetings"


def upsert_boc_meeting(conn: storage.Connection, meeting: BoCMeeting) -> int:
    return storage.upsert_one(conn, _TABLE, meeting)


def upsert_boc_meetings(conn: storage.Connection, meetings: list[BoCMeeting]) -> int:
    return storage.upsert_many(conn, _TABLE, meetings)


def sync_boc_meetings(
    conn: storage.Connection,
    allow_missing_rate_history: bool = True,
) -> int:
    from lseg_toolkit.timeseries.boc.fetcher import BOC_SOURCE, fetch_boc_meetings

    return storage.sync_meetings(
        conn,
        _TABLE,
        lambda known: fetch_boc_meetings(
            allow_missing_rate_history=allow_missing_rate_history, known_dates=known
        ),
        "BoC",
        source=BOC_SOURCE,
        misdated_source="valet+boc_calendar",
    )


def get_boc_meetings(
    conn: storage.Connection,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[dict]:
    return storage.get_meetings(conn, _TABLE, start_date, end_date)


def get_meeting_count(conn: storage.Connection) -> int:
    return storage.get_count(conn, _TABLE)
