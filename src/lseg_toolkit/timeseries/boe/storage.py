"""BoE data storage operations for PostgreSQL/TimescaleDB."""

from __future__ import annotations

from datetime import date

from lseg_toolkit.timeseries._meetings import storage
from lseg_toolkit.timeseries.boe.models import BoEMeeting

_TABLE = "boe_meetings"


def upsert_boe_meeting(conn: storage.Connection, meeting: BoEMeeting) -> int:
    return storage.upsert_one(conn, _TABLE, meeting)


def upsert_boe_meetings(conn: storage.Connection, meetings: list[BoEMeeting]) -> int:
    return storage.upsert_many(conn, _TABLE, meetings)


def sync_boe_meetings(
    conn: storage.Connection,
    api_key: str | None = None,
    allow_missing_rate_history: bool = True,
) -> int:
    from lseg_toolkit.timeseries.boe.fetcher import BOE_SOURCE, fetch_boe_meetings

    return storage.sync_meetings(
        conn,
        _TABLE,
        lambda _known: fetch_boe_meetings(
            api_key=api_key, allow_missing_rate_history=allow_missing_rate_history
        ),
        "BoE",
        source=BOE_SOURCE,
        # The first day of the rate series used to be stored as a decision.
        misdated_source=BOE_SOURCE,
    )


def get_boe_meetings(
    conn: storage.Connection,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[dict]:
    return storage.get_meetings(conn, _TABLE, start_date, end_date)


def get_meeting_count(conn: storage.Connection) -> int:
    return storage.get_count(conn, _TABLE)
