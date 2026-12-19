"""
Job execution logic.

Handles the extraction of data for scheduled jobs.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

import pandas as pd
from psycopg.pq import TransactionStatus

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries.cache import (
    DateGap,
    _schedule,
    detect_gaps,
    fetch_batch_history,
    fetch_single_history,
)
from lseg_toolkit.timeseries.enums import Granularity
from lseg_toolkit.timeseries.fed_funds import parse_ff_continuous_rank
from lseg_toolkit.timeseries.scheduler.config import SchedulerConfig
from lseg_toolkit.timeseries.scheduler.models import (
    ExtractionResult,
    InstrumentSpec,
    JobDefinition,
    JobRunResult,
)
from lseg_toolkit.timeseries.scheduler.state import (
    complete_run,
    create_run,
    get_coverage_batch,
    get_instrument_state,
    get_instrument_states_batch,
    get_job_by_id,
    lock_run,
    unlock_run,
    upsert_instrument_state,
)
from lseg_toolkit.timeseries.storage import (
    FieldMapper,
    load_timestamps,
    save_timeseries,
)

if TYPE_CHECKING:
    from typing import Any

    import psycopg

    from lseg_toolkit.timeseries.client import LSEGDataClient

from lseg_toolkit.timeseries.storage.fetch_coverage import (
    load_fetch_coverage,
    save_fetch_coverage,
)

logger = logging.getLogger(__name__)


@dataclass
class _Plan:
    spec: InstrumentSpec
    instrument_id: int
    state: dict | None = None
    window: tuple[date, date] | None = None
    expected: pd.DatetimeIndex | None = None
    gaps: list[DateGap] = field(default_factory=list)
    chunks: list[tuple[date, date, pd.DataFrame]] = field(default_factory=list)
    error: Exception | None = None


class ExtractionJob:
    """
    Executes an extraction job for a group of instruments.

    Handles:
    - Gap detection (incremental fetches)
    - Chunked backfills for large date ranges
    - Rate limiting
    - Error handling with retries
    - State persistence
    """

    def __init__(
        self,
        job_id: int,
        client: LSEGDataClient,
        config: SchedulerConfig,
    ):
        self.job_id = job_id
        self.client = client
        self.config = config

    def execute(
        self, conn: psycopg.Connection[dict[str, Any]], *, manual: bool = False
    ) -> JobRunResult:
        """Reload the job at firing time. Only manual runs bypass disablement."""
        row = get_job_by_id(conn, self.job_id)
        if row is None:
            raise ValueError(f"Job {self.job_id} not found")
        if not manual and not row["enabled"]:
            logger.info("Skipping disabled job %s", self.job_id)
            return JobRunResult(self.job_id, 0, "skipped", 0, 0, 0, 0, [])

        job = JobDefinition.from_row(row)
        settings = job.model_dump()
        instruments = job.instruments
        if not instruments:
            logger.warning("No instruments in universe for job %s", job.name)
            return JobRunResult(self.job_id, 0, "completed", 0, 0, 0, 0, [])

        instrument_ids = self._ensure_instruments(conn, instruments)
        result = JobRunResult(self.job_id, 0, "running", len(instruments), 0, 0, 0, [])
        run_id = create_run(conn, self.job_id, len(instruments))
        try:
            result.run_id = run_id
            lock_run(conn, run_id)
            conn.commit()
            plans = [
                _Plan(spec, ident)
                for spec, ident in zip(instruments, instrument_ids, strict=True)
            ]
            self._prepare_job(conn, plans, job)
            self._fetch_plans(plans, job.granularity, job.max_chunk_days)
            for plan in plans:
                item = self._extract_instrument(
                    conn, plan.spec, plan.instrument_id, settings, plan=plan
                )
                conn.commit()
                if item.skipped:
                    result.instruments_skipped += 1
                elif item.success:
                    result.instruments_success += 1
                else:
                    result.instruments_failed += 1
                    result.errors.append(f"{item.symbol}: {item.error}")
                result.rows_extracted += item.rows_extracted

            if result.instruments_failed:
                result.status = "partial" if result.instruments_success else "failed"
            elif result.instruments_skipped:
                result.status = "partial" if result.instruments_success else "skipped"
            else:
                result.status = "completed"
            self._finish_run(conn, result)
        except BaseException as exc:
            conn.rollback()
            result.status = "failed" if isinstance(exc, Exception) else "interrupted"
            result.errors.insert(0, f"{type(exc).__name__}: {exc}")
            try:
                self._finish_run(conn, result)
            except Exception:
                # Recover the connection before releasing the session lock.
                conn.rollback()
                logger.exception("Could not finalize scheduler run %s", run_id)
            raise
        finally:
            unlock_run(conn, run_id)
        return result

    @staticmethod
    def _finish_run(
        conn: psycopg.Connection[dict[str, Any]], result: JobRunResult
    ) -> None:
        messages = result.errors[:5]
        if result.instruments_skipped:
            messages.append(
                f"{result.instruments_skipped} skipped (paused or awaiting retry)"
            )
        complete_run(
            conn,
            result.run_id,
            result.status,
            instruments_success=result.instruments_success,
            instruments_failed=result.instruments_failed,
            rows_extracted=result.rows_extracted,
            error_summary="; ".join(messages) or None,
        )
        conn.commit()

    def _ensure_instruments(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        instruments: list[InstrumentSpec],
    ) -> list[int]:
        """Resolve the universe in one SELECT, preserving duplicates and order."""
        if not instruments:
            return []

        symbols = list(dict.fromkeys(spec.symbol for spec in instruments))
        with conn.cursor() as cur:

            def lookup(names: list[str]) -> dict[str, dict]:
                cur.execute(
                    """SELECT symbol, id, lseg_ric, asset_class, data_shape
                       FROM instruments WHERE symbol = ANY(%s)""",
                    [names],
                )
                return {row["symbol"]: row for row in cur.fetchall()}

            existing = lookup(symbols)
            missing = {
                spec.symbol: spec for spec in instruments if spec.symbol not in existing
            }
            if missing:
                # A consistent insertion order avoids deadlocks on overlapping
                # universes. Never overwrite another worker's instrument identity.
                pending = [missing[name] for name in sorted(missing)]
                cur.execute(
                    """
                    INSERT INTO instruments
                        (symbol, name, asset_class, data_shape, lseg_ric)
                    SELECT * FROM unnest(
                        %s::text[], %s::text[], %s::text[], %s::text[], %s::text[]
                    )
                    ON CONFLICT (symbol) DO NOTHING
                    RETURNING symbol, id, lseg_ric, asset_class, data_shape
                """,
                    [
                        [s.symbol for s in pending],
                        [s.name or s.symbol for s in pending],
                        [s.asset_class.value for s in pending],
                        [s.data_shape.value for s in pending],
                        [s.ric for s in pending],
                    ],
                )
                existing.update((row["symbol"], row) for row in cur.fetchall())
                # A concurrent insert may only become visible in a new statement.
                raced = missing.keys() - existing.keys()
                if raced:
                    existing.update(lookup(sorted(raced)))

        ids = []
        for spec in instruments:
            row = existing.get(spec.symbol)
            if row is None:
                raise RuntimeError(f"Could not register instrument {spec.symbol}")
            for column, expected in (
                ("lseg_ric", spec.ric),
                ("asset_class", spec.asset_class.value),
                ("data_shape", spec.data_shape.value),
            ):
                if row[column] != expected:
                    raise ValueError(
                        f"Instrument {spec.symbol} has conflicting {column}: stored "
                        f"{row[column]!r}, expected {expected!r}. Reconcile the "
                        "instrument and its history before retrying."
                    )
            ids.append(row["id"])
        return ids

    @staticmethod
    def _gaps(
        conn: psycopg.Connection[dict[str, Any]],
        spec: InstrumentSpec,
        instrument_id: int,
        start: date,
        end: date,
        granularity: Granularity,
        expected: pd.DatetimeIndex | None,
        *,
        refresh_mutable: bool = True,
    ) -> list[DateGap]:
        """Read fresh evidence by ID on each side of the transactional writes."""
        if expected is None:
            coverage = load_fetch_coverage(conn, instrument_id, granularity, start, end)
            cached = None
        else:
            coverage = None
            cached = pd.DataFrame(
                index=load_timestamps(
                    conn,
                    spec.symbol,
                    start,
                    end,
                    granularity,
                    data_shape=spec.data_shape,
                    instrument_id=instrument_id,
                )
            )
        return detect_gaps(
            conn,
            spec.symbol,
            start,
            end,
            granularity,
            expected_timestamps=expected,
            cached_data=cached,
            covered_ranges=coverage,
            refresh_mutable=refresh_mutable,
        )

    def _extraction_window(
        self, state: dict | None, lookback_days: int, granularity: Granularity
    ) -> tuple[date, date] | None:
        """Return the UTC window, or None while paused or awaiting retry."""
        now = datetime.now(UTC)
        if state:
            retry_at = state.get("next_retry_at")
            failures = state.get("consecutive_failures") or 0
            if failures >= self.config.consecutive_failure_threshold or (
                retry_at is not None and retry_at > now
            ):
                return None

        end = now.date()
        start = (state and state.get("last_success_date")) or end - timedelta(
            days=lookback_days
        )
        if granularity not in (
            Granularity.DAILY,
            Granularity.WEEKLY,
            Granularity.MONTHLY,
        ):
            start = max(
                start, end - timedelta(days=self.config.intraday_retention_days)
            )
        return start, end

    def _set_window(
        self, plan: _Plan, lookback_days: int, granularity: Granularity
    ) -> None:
        plan.window = self._extraction_window(plan.state, lookback_days, granularity)
        if plan.window:
            plan.expected = _schedule(plan.spec.symbol, *plan.window, granularity, None)

    def _prepare_job(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        plans: list[_Plan],
        job: JobDefinition,
    ) -> None:
        """Batch state and request-coverage reads before any provider calls."""
        granularity = job.granularity
        with conn.transaction():
            states = get_instrument_states_batch(
                conn, self.job_id, [p.instrument_id for p in plans]
            )
            windows = {}
            for plan in plans:
                plan.state = states.get(plan.instrument_id)
                try:
                    self._set_window(plan, job.lookback_days, granularity)
                    if plan.window and plan.expected is None:
                        windows[plan.instrument_id] = plan.window
                except Exception as exc:
                    plan.error = exc
            coverage = get_coverage_batch(conn, granularity.value, windows)

        for plan in plans:
            if not plan.window or plan.error:
                continue
            try:
                if plan.expected is None:
                    plan.gaps = detect_gaps(
                        conn,
                        plan.spec.symbol,
                        *plan.window,
                        granularity,
                        covered_ranges=coverage[plan.instrument_id],
                    )
                else:
                    with conn.transaction():
                        plan.gaps = self._gaps(
                            conn,
                            plan.spec,
                            plan.instrument_id,
                            *plan.window,
                            granularity,
                            plan.expected,
                        )
            except Exception as exc:
                plan.error = exc

    def _fetch_plans(
        self, plans: list[_Plan], granularity: Granularity, max_chunk_days: int
    ) -> None:
        """Group identical chunks within one job interval, with no open DB transaction."""
        if max_chunk_days <= 0:
            raise ValueError("max_chunk_days must be positive")
        groups: dict[tuple[date, date, bool], list[_Plan]] = {}
        for plan in plans:
            is_ff = parse_ff_continuous_rank(plan.spec.ric) is not None
            for gap in plan.gaps:
                current = gap.start
                while current <= gap.end:
                    last = min(current + timedelta(days=max_chunk_days - 1), gap.end)
                    groups.setdefault((current, last, is_ff), []).append(plan)
                    current = last + timedelta(days=1)

        for (first, last, _), tasks in groups.items():
            pending = [plan for plan in tasks if plan.error is None]
            if not pending:
                continue
            batch = {}
            if "_fetch_timeseries" not in vars(self):
                batch = fetch_batch_history(
                    self.client,
                    [p.spec.ric for p in pending],
                    first,
                    last,
                    granularity,
                    max_batch_size=self.config.max_rics_per_batch,
                )
            for plan in pending:
                try:
                    df = (
                        batch[plan.spec.ric]
                        if batch
                        else self._fetch_timeseries(plan.spec, first, last, granularity)
                    )
                    if isinstance(df, Exception):
                        raise df
                    if df is None:
                        raise ValueError(f"No provider response for {plan.spec.symbol}")
                    plan.chunks.append((first, last, df))
                except Exception as exc:
                    plan.error = exc
                    plan.chunks.clear()

    @staticmethod
    def _save_chunks(
        conn: psycopg.Connection[dict[str, Any]],
        plan: _Plan,
        granularity: Granularity,
    ) -> int:
        spec = plan.spec
        total = 0
        for first, last, df in plan.chunks:
            if not df.empty:
                frame = FieldMapper.provider_frame(df, spec.data_shape, spec.ric)
                rows = save_timeseries(
                    conn,
                    plan.instrument_id,
                    frame,
                    granularity,
                    data_shape=spec.data_shape,
                )
                if not rows:
                    raise DataRetrievalError(f"No observations saved for {spec.symbol}")
                total += rows
            # A genuine empty response also proves the request completed.
            save_fetch_coverage(conn, plan.instrument_id, granularity, first, last)
        return total

    def _extract_instrument(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        spec: InstrumentSpec,
        instrument_id: int,
        job: dict,
        *,
        plan: _Plan | None = None,
    ) -> ExtractionResult:
        """Commit observations, coverage and the success watermark atomically."""
        granularity = Granularity(job["granularity"])
        try:
            if plan is None:
                plan = _Plan(spec, instrument_id)
                with conn.transaction():
                    plan.state = get_instrument_state(conn, self.job_id, instrument_id)
                    self._set_window(plan, job["lookback_days"], granularity)
                    if plan.window:
                        plan.gaps = self._gaps(
                            conn,
                            spec,
                            instrument_id,
                            *plan.window,
                            granularity,
                            plan.expected,
                        )
                self._fetch_plans([plan], granularity, job["max_chunk_days"])
            if plan.error is not None:
                raise plan.error
            if plan.window is None:
                return ExtractionResult(
                    instrument_id, spec.symbol, success=False, skipped=True
                )
            start, end = plan.window
            with conn.transaction():
                rows = self._save_chunks(conn, plan, granularity)
                if plan.gaps and self._gaps(
                    conn,
                    spec,
                    instrument_id,
                    start,
                    end,
                    granularity,
                    plan.expected,
                    refresh_mutable=False,
                ):
                    raise ValueError(
                        "Requested coverage remains incomplete after fetch"
                    )
                upsert_instrument_state(
                    conn, self.job_id, instrument_id, success=True, last_date=end
                )
            logger.info(
                "%s: Extracted %s rows (%s to %s)", spec.symbol, rows, start, end
            )
            return ExtractionResult(
                instrument_id,
                spec.symbol,
                success=True,
                rows_extracted=rows,
                start_date=start,
                end_date=end,
            )
        except Exception as exc:
            # A custom fetcher may itself have failed in an implicit transaction.
            if conn.info.transaction_status == TransactionStatus.INERROR:
                conn.rollback()
            logger.error("%s: Extraction failed - %s", spec.symbol, exc)
            failures = (
                plan.state.get("consecutive_failures", 0) if plan and plan.state else 0
            )
            retry_delay = self.config.retry_base_delay * 2 ** min(failures, 5)
            upsert_instrument_state(
                conn,
                self.job_id,
                instrument_id,
                success=False,
                error_message=str(exc)[:500],
                retry_delay_seconds=min(retry_delay, self.config.retry_max_delay),
            )
            return ExtractionResult(
                instrument_id, spec.symbol, success=False, error=str(exc)
            )

    def _fetch_gap(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        spec: InstrumentSpec,
        instrument_id: int,
        start_date: date,
        end_date: date,
        granularity: Granularity,
        max_chunk_days: int,
    ) -> int:
        """Fetch one standalone gap, then persist its chunks together."""
        plan = _Plan(spec, instrument_id, gaps=[DateGap(start_date, end_date)])
        self._fetch_plans([plan], granularity, max_chunk_days)
        if plan.error:
            raise plan.error
        with conn.transaction():
            return self._save_chunks(conn, plan, granularity)

    def _fetch_timeseries(
        self,
        spec: InstrumentSpec,
        start_date: date,
        end_date: date,
        granularity: Granularity,
    ):
        """
        Fetch timeseries for one instrument/date chunk.

        FF continuous ranks must use the dedicated Fed Funds extraction path so
        session_date and source_contract are populated correctly.
        """
        return fetch_single_history(
            self.client, spec.ric, start_date, end_date, granularity
        )


def run_job_now(
    conn: psycopg.Connection[dict[str, Any]],
    job_id: int,
    client: LSEGDataClient,
    config: SchedulerConfig | None = None,
) -> JobRunResult:
    """
    Run a job immediately (manual trigger).

    Args:
        conn: Database connection.
        job_id: Job ID to run.
        client: LSEG data client.
        config: Optional scheduler config (uses defaults if not provided).

    Returns:
        JobRunResult with extraction summary.
    """
    if config is None:
        config = SchedulerConfig()

    job = ExtractionJob(job_id, client, config)
    return job.execute(conn, manual=True)
