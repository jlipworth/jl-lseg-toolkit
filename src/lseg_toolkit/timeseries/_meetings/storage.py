"""PostgreSQL queries shared by the four meeting tables."""

import logging
from collections.abc import Callable, Sequence
from datetime import date
from functools import cache
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from .models import BaseMeeting

logger = logging.getLogger(__name__)
Connection = psycopg.Connection[dict[str, Any]]
_TABLES = {"boc_meetings", "boe_meetings", "ecb_meetings", "fomc_meetings"}
_DEFAULTED = ("dissent_count", "is_scheduled", "has_sep", "has_presser")


def _table(name: str) -> sql.Identifier:
    if name not in _TABLES:
        raise ValueError(f"Unknown meeting table {name!r}")
    return sql.Identifier(name)


@cache
def _upsert(table: str, returning: bool) -> sql.Composed:
    columns = BaseMeeting.model_fields
    assignments = []
    for name in columns:
        if name in ("meeting_date", "source"):
            continue
        column = sql.Identifier(name)
        # Use the model's defaults on insert only. On conflict, omitted flags
        # and vote counts must not reset previously enriched records.
        incoming = sql.SQL("EXCLUDED.{}").format(column)
        if name in _DEFAULTED:
            incoming = sql.SQL("CASE WHEN {} THEN {} END").format(
                sql.Placeholder(f"set_{name}"), incoming
            )
        replacement = sql.SQL("COALESCE({}, existing.{})").format(incoming, column)
        if name in ("decision", "rate_change_bps"):
            # A revised rate invalidates the previous comparison even when
            # the prior meeting is unresolved and no new comparison is known.
            replacement = sql.SQL("""CASE
                WHEN (EXCLUDED.rate_lower IS NOT NULL AND
                      EXCLUDED.rate_lower IS DISTINCT FROM existing.rate_lower)
                  OR (EXCLUDED.rate_upper IS NOT NULL AND
                      EXCLUDED.rate_upper IS DISTINCT FROM existing.rate_upper)
                    THEN {}
                ELSE {}
            END""").format(incoming, replacement)
        # Automated updates may fill gaps in a manual row, but only another
        # manual edit may replace a populated value on that row.
        assignments.append(
            sql.SQL("""{0} = CASE
                WHEN existing.source = 'manual' AND EXCLUDED.source <> 'manual'
                    THEN COALESCE(existing.{0}, {1})
                ELSE {2}
            END""").format(column, incoming, replacement)
        )
    return sql.SQL("""
        INSERT INTO {} AS existing ({}, updated_at) VALUES ({}, NOW())
        ON CONFLICT (meeting_date) DO UPDATE SET {},
            source = CASE
                WHEN EXCLUDED.source = 'manual' THEN EXCLUDED.source
                WHEN existing.source = 'manual' THEN existing.source
                WHEN EXCLUDED.rate_upper IS NOT NULL OR EXCLUDED.rate_lower IS NOT NULL
                    THEN EXCLUDED.source
                ELSE COALESCE(existing.source, EXCLUDED.source)
            END,
            updated_at = NOW()
        {}
    """).format(
        _table(table),
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(map(sql.Placeholder, columns)),
        sql.SQL(", ").join(assignments),
        sql.SQL("RETURNING id") if returning else sql.SQL(""),
    )


def _params(meeting: BaseMeeting) -> dict[str, Any]:
    values = meeting.model_dump()
    if meeting.decision is not None:
        values["decision"] = meeting.decision.value
    for name in _DEFAULTED:
        values[f"set_{name}"] = name in meeting.model_fields_set
    return values


def upsert_one(conn: Connection, table: str, meeting: BaseMeeting) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_upsert(table, True), _params(meeting))
        row = cur.fetchone()
        return int(row["id"]) if row else 0


def upsert_many(conn: Connection, table: str, meetings: Sequence[BaseMeeting]) -> int:
    if not meetings:
        return 0
    # psycopg uses a savepoint when the caller already owns a transaction.
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(_upsert(table, False), map(_params, meetings))
    return len(meetings)


def sync_meetings(
    conn: Connection,
    table: str,
    fetch_fn: Callable[[], Sequence[BaseMeeting]],
    label: str,
) -> int:
    """Fetch before opening the write transaction."""
    count = upsert_many(conn, table, fetch_fn())
    logger.info("Upserted %d %s meetings", count, label)
    return count


def get_meetings(
    conn: Connection,
    table: str,
    start_date: date | None,
    end_date: date | None,
    decision: str | None = None,
) -> list[dict]:
    conditions = []
    params: dict[str, date | str] = {}
    if start_date:
        conditions.append(sql.SQL("meeting_date >= %(start_date)s"))
        params["start_date"] = start_date
    if end_date:
        conditions.append(sql.SQL("meeting_date <= %(end_date)s"))
        params["end_date"] = end_date
    if decision:
        conditions.append(sql.SQL("decision = %(decision)s"))
        params["decision"] = decision

    where = sql.SQL(" AND ").join(conditions) if conditions else sql.SQL("TRUE")
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            sql.SQL("SELECT * FROM {} WHERE {} ORDER BY meeting_date DESC").format(
                _table(table), where
            ),
            params,
        )
        return cur.fetchall()


def get_count(conn: Connection, table: str) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            sql.SQL("SELECT COUNT(*) AS meeting_count FROM {}").format(_table(table))
        )
        row = cur.fetchone()
        return int(row["meeting_count"]) if row else 0
