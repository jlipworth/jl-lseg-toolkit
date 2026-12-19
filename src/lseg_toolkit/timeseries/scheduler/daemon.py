"""
Scheduler daemon.

Long-running daemon for scheduled data extraction using APScheduler.
"""

from __future__ import annotations

import logging
import signal
import sys
import threading

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from lseg_toolkit.timeseries.client import LSEGDataClient
from lseg_toolkit.timeseries.config import DatabaseConfig
from lseg_toolkit.timeseries.scheduler.config import SchedulerConfig
from lseg_toolkit.timeseries.scheduler.jobs import ExtractionJob
from lseg_toolkit.timeseries.scheduler.state import (
    get_enabled_jobs,
    interrupt_stale_runs,
)
from lseg_toolkit.timeseries.storage import get_connection, init_db

logger = logging.getLogger(__name__)


class ExtractionDaemon:
    """
    Long-running daemon for scheduled data extraction.

    Features:
    - APScheduler with in-memory job store (jobs loaded from database)
    - Graceful shutdown on SIGTERM/SIGINT
    - Automatic job recovery on restart
    - Priority-based job execution
    - Session health monitoring
    """

    def __init__(
        self,
        config: SchedulerConfig | None = None,
        db_config: DatabaseConfig | None = None,
    ):
        self.config = config or SchedulerConfig.from_env()
        self.db_config = db_config or DatabaseConfig.from_env()
        self.scheduler: BackgroundScheduler | None = None
        self.client: LSEGDataClient | None = None
        self._shutdown = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._health_check_thread: threading.Thread | None = None

    def setup(self) -> None:
        """Initialize daemon components."""
        logger.info("Setting up extraction daemon...")

        # Initialize database schema
        init_db(self.db_config)

        # Clean up any zombie runs from previous daemon instance
        self._cleanup_zombie_runs()

        # First use opens the shared session lazily.
        self.client = LSEGDataClient(config=self.config.client_config())

        # Setup APScheduler with in-memory job store
        # Jobs are loaded from scheduler_jobs table on startup
        jobstores = {"default": MemoryJobStore()}
        executors = {"default": ThreadPoolExecutor(max_workers=self.config.max_workers)}
        job_defaults = {
            "coalesce": self.config.coalesce,
            "misfire_grace_time": self.config.misfire_grace_time,
        }

        self.scheduler = BackgroundScheduler(
            jobstores=jobstores,
            executors=executors,
            job_defaults=job_defaults,
            timezone="America/New_York",
        )

        # Register signal handlers
        signal.signal(signal.SIGTERM, self._handle_shutdown)
        signal.signal(signal.SIGINT, self._handle_shutdown)

        logger.info("Daemon setup complete")

    def _cleanup_zombie_runs(self) -> None:
        """Recover abandoned runs without disturbing other workers."""
        with get_connection(config=self.db_config) as conn:
            count = interrupt_stale_runs(conn)
            if count:
                logger.warning("Recovered %d abandoned runs", count)

    def load_jobs(self) -> int:
        """
        Load job definitions from database and schedule them.

        Returns:
            Number of jobs loaded.
        """
        logger.info("Loading scheduled jobs...")

        with get_connection(config=self.db_config) as conn:
            jobs = get_enabled_jobs(conn)

        count = 0
        for job in jobs:
            try:
                self._schedule_job(job)
                logger.info(f"Scheduled job: {job['name']} ({job['schedule_cron']})")
                count += 1
            except Exception as e:
                logger.error(f"Failed to schedule job {job['name']}: {e}")

        logger.info(f"Loaded {count} jobs")
        return count

    def _schedule_job(self, job: dict) -> None:
        """Schedule a single job with APScheduler."""
        if self.scheduler is None:
            raise RuntimeError("Scheduler not initialized. Call setup() first.")

        trigger = CronTrigger.from_crontab(
            job["schedule_cron"], timezone=self.scheduler.timezone
        )

        self.scheduler.add_job(
            func=self._run_job,
            trigger=trigger,
            id=f"job_{job['id']}",
            name=job["name"],
            args=[job["id"]],
            replace_existing=True,
        )

    def _run_job(self, job_id: int) -> None:
        """Execute a scheduled job."""
        logger.info(f"Starting scheduled job {job_id}")

        if self._shutdown.is_set():
            return

        try:
            if self.client is None:
                raise RuntimeError("Client not initialized. Call setup() first.")

            with get_connection(config=self.db_config) as conn:
                job_executor = ExtractionJob(
                    job_id=job_id,
                    client=self.client,
                    config=self.config,
                )
                result = job_executor.execute(conn)

            logger.info(
                "Job %s completed: %s/%s instruments, %s skipped, %s rows, status=%s",
                job_id,
                result.instruments_success,
                result.instruments_total,
                result.instruments_skipped,
                result.rows_extracted,
                result.status,
            )

        except Exception as e:
            logger.error(f"Job {job_id} failed: {e}", exc_info=True)

    def start(self) -> None:
        """Start the daemon (blocking)."""
        if self.scheduler is None:
            raise RuntimeError("Daemon not set up. Call setup() first.")

        try:
            with self._lifecycle_lock:
                if self._shutdown.is_set():
                    return
                self.scheduler.start()
                self._start_health_check()
            logger.info("Daemon started. Press Ctrl+C to stop.")
            self._shutdown.wait()
        finally:
            self.stop()

    def _check_session(self) -> None:
        """The client locks each SDK attempt and close, releasing during backoff."""
        client = self.client
        if self._shutdown.is_set() or client is None:
            return
        try:
            if not client.get_data("EUR=", fields=["DSPLY_NAME"]).empty:
                return
        except Exception:
            logger.warning("Session probe failed", exc_info=True)

        if self._shutdown.is_set():
            return
        client.reconnect()
        if (
            not self._shutdown.is_set()
            and client.get_data("EUR=", fields=["DSPLY_NAME"]).empty
        ):
            logger.warning("Session reconnect returned an empty probe")

    def _start_health_check(self) -> None:
        """Start background thread for session health monitoring."""

        def health_check_loop() -> None:
            while not self._shutdown.wait(self.config.session_check_interval):
                try:
                    self._check_session()
                except Exception:
                    logger.exception("Session reconnect failed")

        self._health_check_thread = threading.Thread(
            target=health_check_loop,
            daemon=True,
            name="session-health-check",
        )
        self._health_check_thread.start()

    def _handle_shutdown(self, _signum, _frame) -> None:
        """Wake the main loop. Never join workers from a signal handler."""
        self._shutdown.set()

    def stop(self) -> None:
        """Drain workers and join the health thread before closing the session."""
        self._shutdown.set()
        with self._lifecycle_lock:
            try:
                if self.scheduler and self.scheduler.running:
                    self.scheduler.shutdown(wait=True)
            finally:
                if self._health_check_thread is not None:
                    self._health_check_thread.join()
                    self._health_check_thread = None
                if self.client is not None:
                    self.client.close()
                    self.client = None
        logger.info("Daemon stopped")


def run_daemon(foreground: bool = True) -> ExtractionDaemon | None:
    """
    Main entry point for running the daemon.

    Args:
        foreground: If True, run in foreground (blocking).

    Returns:
        ExtractionDaemon instance if foreground=False, None otherwise.
    """
    # Configure logging
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler()],
    )

    logger.info("Initializing LSEG extraction daemon...")

    try:
        config = SchedulerConfig.from_env()
        db_config = DatabaseConfig.from_env()

        daemon = ExtractionDaemon(config, db_config)
        try:
            daemon.setup()
            daemon.load_jobs()
        except BaseException:
            daemon.stop()
            raise

        if foreground:
            daemon.start()
            return None
        # For non-foreground mode, return the daemon
        # (caller is responsible for managing lifecycle)
        return daemon

    except KeyboardInterrupt:
        logger.info("Interrupted by user")
        sys.exit(0)
    except Exception as e:
        logger.error(f"Daemon failed: {e}", exc_info=True)
        sys.exit(1)
