"""
Scheduler state management.

Database operations for tracking job definitions, extraction state, and run history.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from lseg_toolkit.timeseries.scheduler.models import JobDefinition, JobSchedule

if TYPE_CHECKING:
    from typing import Any

    import psycopg

# =============================================================================
# Job Operations
# =============================================================================


def get_all_jobs(
    conn: psycopg.Connection[dict[str, Any]], *, enabled_only: bool = False
) -> list[dict]:
    """List job definitions, optionally filtering out disabled jobs."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, name, description, instrument_group, granularity,
                   schedule_cron, priority, enabled, lookback_days, max_chunk_days
            FROM scheduler_jobs
            WHERE NOT %s OR enabled
            ORDER BY priority, name
        """,
            [enabled_only],
        )
        return list(cur.fetchall())


def get_enabled_jobs(conn: psycopg.Connection[dict[str, Any]]) -> list[dict]:
    """Get all enabled job definitions."""
    return get_all_jobs(conn, enabled_only=True)


def get_job_by_name(conn: psycopg.Connection[dict[str, Any]], name: str) -> dict | None:
    """Get job definition by name."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, name, description, instrument_group, granularity,
                   schedule_cron, priority, enabled, lookback_days, max_chunk_days
            FROM scheduler_jobs
            WHERE name = %s
        """,
            [name],
        )
        return cur.fetchone()


def get_job_by_id(conn: psycopg.Connection[dict[str, Any]], job_id: int) -> dict | None:
    """Get job definition by ID."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, name, description, instrument_group, granularity,
                   schedule_cron, priority, enabled, lookback_days, max_chunk_days
            FROM scheduler_jobs
            WHERE id = %s
        """,
            [job_id],
        )
        return cur.fetchone()


def create_job(
    conn: psycopg.Connection[dict[str, Any]],
    name: str,
    instrument_group: str,
    granularity: str,
    schedule_cron: str,
    description: str | None = None,
    priority: int = 50,
    enabled: bool = True,
    lookback_days: int = 5,
    max_chunk_days: int = 30,
) -> int:
    """Create a new job definition."""
    job = JobDefinition(
        name=name,
        instrument_group=instrument_group,
        granularity=granularity,
        schedule=JobSchedule(cron=schedule_cron),
        description=description,
        priority=priority,
        enabled=enabled,
        lookback_days=lookback_days,
        max_chunk_days=max_chunk_days,
    )
    return insert_job(conn, job)


def insert_job(conn: psycopg.Connection[dict[str, Any]], job: JobDefinition) -> int:
    """Persist an already validated job."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO scheduler_jobs
                (name, description, instrument_group, granularity, schedule_cron,
                 priority, enabled, lookback_days, max_chunk_days)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """,
            [
                job.name,
                job.description,
                job.instrument_group,
                job.granularity.value,
                job.schedule.cron,
                job.priority,
                job.enabled,
                job.lookback_days,
                job.max_chunk_days,
            ],
        )
        result = cur.fetchone()
        if result is None:
            raise RuntimeError("INSERT RETURNING id produced no row")
        return result["id"]


def update_job_enabled(
    conn: psycopg.Connection[dict[str, Any]], job_id: int, enabled: bool
) -> None:
    """Enable or disable a job."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE scheduler_jobs
            SET enabled = %s, updated_at = NOW()
            WHERE id = %s
        """,
            [enabled, job_id],
        )


def delete_job(conn: psycopg.Connection[dict[str, Any]], job_id: int) -> None:
    """Delete a job and its associated state."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM scheduler_jobs WHERE id = %s", [job_id])


# =============================================================================
# State Operations
# =============================================================================


def get_instrument_state(
    conn: psycopg.Connection[dict[str, Any]], job_id: int, instrument_id: int
) -> dict | None:
    """Get extraction state for a specific instrument in a job."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, job_id, instrument_id, last_success_date,
                   last_attempt_at, last_success_at, consecutive_failures,
                   next_retry_at, error_message
            FROM scheduler_state
            WHERE job_id = %s AND instrument_id = %s
        """,
            [job_id, instrument_id],
        )
        return cur.fetchone()


def get_instrument_states_batch(
    conn: psycopg.Connection[dict[str, Any]], job_id: int, instrument_ids: list[int]
) -> dict[int, dict]:
    """Read retry state and watermarks for the entire job in one query."""
    if not instrument_ids:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, job_id, instrument_id, last_success_date,
                   last_attempt_at, last_success_at, consecutive_failures,
                   next_retry_at, error_message
            FROM scheduler_state
            WHERE job_id = %s AND instrument_id = ANY(%s)
            """,
            [job_id, instrument_ids],
        )
        return {row["instrument_id"]: row for row in cur.fetchall()}


def get_coverage_batch(
    conn: psycopg.Connection[dict[str, Any]],
    granularity: str,
    windows: dict[int, tuple[date, date]],
) -> dict[int, list[tuple[date, date]]]:
    """Read only coverage overlapping each instrument's own window."""
    coverage: dict[int, list[tuple[date, date]]] = {key: [] for key in windows}
    if not windows:
        return coverage
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.instrument_id, c.start_date, c.end_date
            FROM fetch_coverage c
            JOIN unnest(%s::bigint[], %s::date[], %s::date[])
                AS w(id, first_day, last_day) ON w.id = c.instrument_id
            WHERE c.granularity = %s
                AND c.start_date <= w.last_day AND c.end_date >= w.first_day
            """,
            [
                list(windows),
                [w[0] for w in windows.values()],
                [w[1] for w in windows.values()],
                granularity,
            ],
        )
        for row in cur.fetchall():
            coverage[row["instrument_id"]].append((row["start_date"], row["end_date"]))
    return coverage


def upsert_instrument_state(
    conn: psycopg.Connection[dict[str, Any]],
    job_id: int,
    instrument_id: int,
    success: bool,
    last_date: date | None = None,
    error_message: str | None = None,
    retry_delay_seconds: int = 3600,
) -> None:
    """Update or insert extraction state for an instrument."""
    now = datetime.now(UTC)

    if success:
        # Success: reset failures, update success timestamp
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO scheduler_state
                    (job_id, instrument_id, last_success_date, last_attempt_at,
                     last_success_at, consecutive_failures, error_message)
                VALUES (%s, %s, %s, %s, %s, 0, NULL)
                ON CONFLICT (job_id, instrument_id) DO UPDATE SET
                    last_success_date = COALESCE(EXCLUDED.last_success_date, scheduler_state.last_success_date),
                    last_attempt_at = EXCLUDED.last_attempt_at,
                    last_success_at = EXCLUDED.last_success_at,
                    consecutive_failures = 0,
                    next_retry_at = NULL,
                    error_message = NULL
            """,
                [job_id, instrument_id, last_date, now, now],
            )
    else:
        # Failure: increment failures, set retry time
        next_retry = now + timedelta(seconds=retry_delay_seconds)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO scheduler_state
                    (job_id, instrument_id, last_attempt_at, consecutive_failures,
                     next_retry_at, error_message)
                VALUES (%s, %s, %s, 1, %s, %s)
                ON CONFLICT (job_id, instrument_id) DO UPDATE SET
                    last_attempt_at = EXCLUDED.last_attempt_at,
                    consecutive_failures = scheduler_state.consecutive_failures + 1,
                    next_retry_at = EXCLUDED.next_retry_at,
                    error_message = EXCLUDED.error_message
            """,
                [job_id, instrument_id, now, next_retry, error_message],
            )


def get_failed_instruments(
    conn: psycopg.Connection[dict[str, Any]],
    job_id: int | None = None,
    min_failures: int = 1,
) -> list[dict]:
    """Get instruments with consecutive failures for a job."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.*, i.symbol, j.name AS job_name
            FROM scheduler_state s
            JOIN instruments i ON s.instrument_id = i.id
            JOIN scheduler_jobs j ON s.job_id = j.id
            WHERE (%s::integer IS NULL OR s.job_id = %s) AND s.consecutive_failures >= %s
            ORDER BY s.consecutive_failures DESC
        """,
            [job_id, job_id, min_failures],
        )
        return list(cur.fetchall())


def get_state_summary(
    conn: psycopg.Connection[dict[str, Any]], job_id: int | None = None
) -> list[dict]:
    """Aggregate instrument health across one or all jobs."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT j.name AS job_name, COUNT(*) AS instruments,
                   COUNT(*) FILTER (WHERE s.consecutive_failures = 0) AS healthy,
                   MAX(s.last_success_date) AS last_success
            FROM scheduler_state s
            JOIN scheduler_jobs j ON s.job_id = j.id
            WHERE (%s::integer IS NULL OR j.id = %s)
            GROUP BY j.name ORDER BY j.name
        """,
            [job_id, job_id],
        )
        return list(cur.fetchall())


def get_instruments_ready_for_retry(
    conn: psycopg.Connection[dict[str, Any]], job_id: int
) -> list[dict]:
    """Get instruments that are past their retry time."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.*, i.symbol
            FROM scheduler_state s
            JOIN instruments i ON s.instrument_id = i.id
            WHERE s.job_id = %s
              AND s.consecutive_failures > 0
              AND s.next_retry_at <= NOW()
            ORDER BY s.next_retry_at
        """,
            [job_id],
        )
        return list(cur.fetchall())


def reset_instrument_failures(
    conn: psycopg.Connection[dict[str, Any]], job_id: int, instrument_id: int
) -> None:
    """Reset failure count for an instrument (manual intervention)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE scheduler_state
            SET consecutive_failures = 0, next_retry_at = NULL, error_message = NULL
            WHERE job_id = %s AND instrument_id = %s
        """,
            [job_id, instrument_id],
        )


# =============================================================================
# Run Operations
# =============================================================================


# Separate advisory-lock namespace for scheduler run IDs. The same pooled
# connection is held for the run, across per-instrument commits. A disconnected
# worker loses its lock automatically. Allow a grace period for legacy workers.
_RUN_LOCK_NAMESPACE = 0x4C534547


def interrupt_stale_runs(conn: psycopg.Connection[dict[str, Any]]) -> int:
    """Only recover old runs without a live owner."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE scheduler_runs
            SET status = 'interrupted', completed_at = NOW(),
                error_summary = 'No active worker for stale scheduler run'
            WHERE status = 'running'
              AND started_at < NOW() - INTERVAL '24 hours'
              AND pg_try_advisory_xact_lock(%s, id)
        """,
            [_RUN_LOCK_NAMESPACE],
        )
        return cur.rowcount


def lock_run(conn: psycopg.Connection[dict[str, Any]], run_id: int) -> None:
    """Take ownership before the new row becomes visible to other sessions."""
    conn.execute("SELECT pg_advisory_lock(%s, %s)", (_RUN_LOCK_NAMESPACE, run_id))


def unlock_run(conn: psycopg.Connection[dict[str, Any]], run_id: int) -> None:
    """Release ownership before returning the connection to the pool."""
    conn.execute("SELECT pg_advisory_unlock(%s, %s)", (_RUN_LOCK_NAMESPACE, run_id))
    conn.commit()


def create_run(
    conn: psycopg.Connection[dict[str, Any]], job_id: int, instruments_total: int
) -> int:
    """Create a new job run record."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO scheduler_runs (job_id, instruments_total, status)
            VALUES (%s, %s, 'running')
            RETURNING id
        """,
            [job_id, instruments_total],
        )
        result = cur.fetchone()
        if result is None:
            raise RuntimeError("INSERT RETURNING id produced no row")
        return result["id"]


def complete_run(
    conn: psycopg.Connection[dict[str, Any]],
    run_id: int,
    status: str,
    instruments_success: int,
    instruments_failed: int,
    rows_extracted: int,
    error_summary: str | None = None,
) -> None:
    """Complete a job run record."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE scheduler_runs
            SET completed_at = NOW(),
                status = %s,
                instruments_success = %s,
                instruments_failed = %s,
                rows_extracted = %s,
                error_summary = %s
            WHERE id = %s
        """,
            [
                status,
                instruments_success,
                instruments_failed,
                rows_extracted,
                error_summary,
                run_id,
            ],
        )


def get_recent_runs(
    conn: psycopg.Connection[dict[str, Any]], job_id: int | None = None, limit: int = 20
) -> list[dict]:
    """Get recent job runs."""
    if limit <= 0:
        raise ValueError("limit must be positive")
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT r.*, j.name AS job_name
            FROM scheduler_runs r
            JOIN scheduler_jobs j ON r.job_id = j.id
            WHERE (%s::integer IS NULL OR r.job_id = %s)
            ORDER BY r.started_at DESC
            LIMIT %s
        """,
            [job_id, job_id, limit],
        )
        return list(cur.fetchall())


def get_running_jobs(conn: psycopg.Connection[dict[str, Any]]) -> list[dict]:
    """Get currently running jobs."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT r.*, j.name as job_name
            FROM scheduler_runs r
            JOIN scheduler_jobs j ON r.job_id = j.id
            WHERE r.status = 'running'
            ORDER BY r.started_at
        """)
        return list(cur.fetchall())
