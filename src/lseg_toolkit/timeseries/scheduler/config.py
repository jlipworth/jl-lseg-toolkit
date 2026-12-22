"""
Scheduler configuration.

Provides configuration dataclass for the extraction scheduler daemon.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from lseg_toolkit.timeseries.client import ClientConfig
from lseg_toolkit.timeseries.constants import INTRADAY_RETENTION_DAYS


@dataclass
class SchedulerConfig:
    """Configuration for the extraction scheduler daemon."""

    # APScheduler settings
    max_workers: int = 4
    coalesce: bool = True  # Combine missed runs into single execution
    misfire_grace_time: int = 300  # 5 minutes grace for missed jobs

    # Rate limiting (must match LSEG API limits)
    rate_limit_delay: float = 0.05  # seconds between requests
    max_rics_per_batch: int = 100  # max RICs per API call

    # Retry settings
    max_retries: int = 3
    # First wait between attempts at one request, doubling each time. A failed
    # instrument then waits for retry_base_delay before the job asks again.
    request_retry_delay: float = 5.0  # seconds
    retry_base_delay: int = 60  # seconds
    retry_max_delay: int = 3600  # 1 hour cap
    # After this many consecutive failures, retry about once a day. The delay is
    # under 24 hours so a daily job's next firing is not itself skipped.
    consecutive_failure_threshold: int = 5
    failing_retry_delay: int = 20 * 3600

    # Intraday constraints
    intraday_retention_days: int = INTRADAY_RETENTION_DAYS

    # Default job settings
    default_lookback_days: int = 5
    default_max_chunk_days: int = 30

    # Priority levels (lower = higher priority)
    priority_realtime: int = 10
    priority_daily_eod: int = 20
    priority_intraday: int = 30
    priority_catchup: int = 50
    priority_backfill: int = 80

    # Session health check interval (seconds)
    session_check_interval: int = 300  # 5 minutes

    def __post_init__(self) -> None:
        for name in (
            "max_workers",
            "misfire_grace_time",
            "max_rics_per_batch",
            "consecutive_failure_threshold",
            "intraday_retention_days",
            "default_lookback_days",
            "default_max_chunk_days",
            "session_check_interval",
        ):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        for name in (
            "rate_limit_delay",
            "max_retries",
            "request_retry_delay",
            "retry_base_delay",
            "retry_max_delay",
            "failing_retry_delay",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} cannot be negative")

    def client_config(self) -> ClientConfig:
        """The client counts total attempts, so zero retries still needs one attempt."""
        return ClientConfig(
            rate_limit_delay=self.rate_limit_delay,
            max_rics_per_request=self.max_rics_per_batch,
            max_retries=max(1, self.max_retries),
            retry_delay=self.request_retry_delay,
        )

    @classmethod
    def from_env(cls) -> SchedulerConfig:
        """Load configuration from environment variables."""
        return cls(
            max_workers=int(os.getenv("SCHEDULER_MAX_WORKERS", "4")),
            coalesce=os.getenv("SCHEDULER_COALESCE", "true").lower() == "true",
            misfire_grace_time=int(os.getenv("SCHEDULER_MISFIRE_GRACE", "300")),
            rate_limit_delay=float(os.getenv("SCHEDULER_RATE_LIMIT", "0.05")),
            max_rics_per_batch=int(os.getenv("SCHEDULER_MAX_RICS", "100")),
            max_retries=int(os.getenv("SCHEDULER_MAX_RETRIES", "3")),
            request_retry_delay=float(os.getenv("SCHEDULER_REQUEST_RETRY_DELAY", "5")),
            retry_base_delay=int(os.getenv("SCHEDULER_RETRY_DELAY", "60")),
            retry_max_delay=int(os.getenv("SCHEDULER_RETRY_MAX", "3600")),
            consecutive_failure_threshold=int(
                os.getenv("SCHEDULER_FAILURE_THRESHOLD", "5")
            ),
            intraday_retention_days=int(
                os.getenv("SCHEDULER_INTRADAY_RETENTION", str(INTRADAY_RETENTION_DAYS))
            ),
            default_lookback_days=int(os.getenv("SCHEDULER_LOOKBACK_DAYS", "5")),
            default_max_chunk_days=int(os.getenv("SCHEDULER_MAX_CHUNK_DAYS", "30")),
            session_check_interval=int(
                os.getenv("SCHEDULER_SESSION_CHECK_INTERVAL", "300")
            ),
        )
