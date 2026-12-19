"""
CLI commands for scheduler management.

Provides command-line interface for managing extraction jobs.
"""

from __future__ import annotations

import argparse
import logging
import sys

from lseg_toolkit.timeseries.config import DatabaseConfig
from lseg_toolkit.timeseries.enums import Granularity
from lseg_toolkit.timeseries.scheduler.config import SchedulerConfig
from lseg_toolkit.timeseries.scheduler.default_jobs import (
    ensure_ff_strip_jobs,
    ensure_rate_decision_jobs,
)
from lseg_toolkit.timeseries.scheduler.models import JobDefinition, JobSchedule
from lseg_toolkit.timeseries.scheduler.state import (
    delete_job,
    get_all_jobs,
    get_enabled_jobs,
    get_failed_instruments,
    get_job_by_name,
    get_recent_runs,
    get_state_summary,
    insert_job,
    reset_instrument_failures,
    update_job_enabled,
)
from lseg_toolkit.timeseries.scheduler.universes import get_available_groups
from lseg_toolkit.timeseries.storage import get_connection, get_instrument_id

logger = logging.getLogger(__name__)


def _positive_limit(value: str) -> int:
    limit = int(value)
    if limit <= 0:
        raise argparse.ArgumentTypeError("limit must be positive")
    return limit


def create_parser() -> argparse.ArgumentParser:
    """Build the scheduler command parser."""
    parser = argparse.ArgumentParser(
        description="LSEG Data Extraction Scheduler",
        prog="lseg-scheduler",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    _register_daemon(subparsers)
    _register_add_job(subparsers)
    _register_seed(subparsers)
    _register_job_actions(subparsers)
    _register_state(subparsers)
    return parser


def _register_daemon(subparsers: argparse._SubParsersAction) -> None:
    start_parser = subparsers.add_parser("start", help="Start the scheduler daemon")
    start_parser.set_defaults(func=cmd_start)
    start_parser.add_argument(
        "--foreground",
        "-f",
        action="store_true",
        help="Run in foreground (default)",
    )

    # Status
    subparsers.add_parser(
        "status", help="Show daemon status and scheduled jobs"
    ).set_defaults(func=cmd_status)

    # List jobs
    jobs_parser = subparsers.add_parser("jobs", help="List extraction jobs")
    jobs_parser.set_defaults(func=cmd_jobs)
    jobs_parser.add_argument(
        "--all", "-a", action="store_true", help="Include disabled jobs"
    )

    # List groups
    subparsers.add_parser(
        "groups", help="List available instrument groups"
    ).set_defaults(func=cmd_groups)


def _register_add_job(subparsers: argparse._SubParsersAction) -> None:
    add_parser = subparsers.add_parser("add-job", help="Add a new extraction job")
    add_parser.set_defaults(func=cmd_add_job)
    add_parser.add_argument("--name", "-n", required=True, help="Job name (unique)")
    add_parser.add_argument("--group", "-g", required=True, help="Instrument group")
    add_parser.add_argument(
        "--granularity",
        required=True,
        choices=[value.value for value in Granularity if value != Granularity.TICK],
        help="Data granularity (tick excluded - use lseg-extract for tick data)",
    )
    add_parser.add_argument(
        "--cron", "-c", required=True, help="Cron schedule (e.g., '0 18 * * mon-fri')"
    )
    add_parser.add_argument(
        "--priority",
        "-p",
        type=int,
        default=50,
        help="Priority (1=highest, 100=lowest)",
    )
    add_parser.add_argument("--description", "-d", help="Job description")
    add_parser.add_argument(
        "--lookback", type=int, default=5, help="Lookback days for gap filling"
    )
    add_parser.add_argument(
        "--chunk-days", type=int, default=30, help="Max days per extraction chunk"
    )


def _register_seed(subparsers: argparse._SubParsersAction) -> None:
    subparsers.add_parser(
        "seed-ff-strip",
        help="Create the default FF strip daily/hourly jobs if missing",
    ).set_defaults(func=cmd_seed_ff_strip)

    # Seed rate-decision-modeling jobs
    seed_rd_parser = subparsers.add_parser(
        "seed-rate-decision-modeling",
        help=(
            "Create the default rate-decision-modeling daily jobs "
            "(OIS USD/EUR/GBP/G7, benchmark fixings, EURIBOR fixings)"
        ),
    )
    seed_rd_parser.set_defaults(func=cmd_seed_rate_decision_modeling)
    seed_rd_parser.add_argument(
        "--skip-eur-ois",
        action="store_true",
        help="Skip ois_eur_daily even if EUR_OIS_TENORS is wired",
    )
    seed_rd_parser.add_argument(
        "--include-eur-ois",
        action="store_true",
        help="Force ois_eur_daily even if EUR_OIS_TENORS is empty",
    )


def _register_job_actions(subparsers: argparse._SubParsersAction) -> None:
    for command in ("enable", "disable"):
        toggle = subparsers.add_parser(command, help=f"{command.title()} a job")
        toggle.set_defaults(func=cmd_set_enabled, enabled=command == "enable")
        toggle.add_argument("name", help="Job name")

    # Delete job
    delete_parser = subparsers.add_parser("delete-job", help="Delete a job")
    delete_parser.set_defaults(func=cmd_delete_job)
    delete_parser.add_argument("name", help="Job name")
    delete_parser.add_argument(
        "--force", "-f", action="store_true", help="Skip confirmation"
    )

    # Run job manually
    run_parser = subparsers.add_parser("run", help="Run a job manually")
    run_parser.set_defaults(func=cmd_run)
    run_parser.add_argument("name", help="Job name")


def _register_state(subparsers: argparse._SubParsersAction) -> None:
    state_parser = subparsers.add_parser("state", help="Show extraction state")
    state_parser.set_defaults(func=cmd_state)
    state_parser.add_argument("--job", "-j", help="Filter by job name")
    state_parser.add_argument(
        "--failed", "-f", action="store_true", help="Show only failed instruments"
    )

    # Reset failures
    reset_parser = subparsers.add_parser(
        "reset", help="Reset failure count for an instrument"
    )
    reset_parser.set_defaults(func=cmd_reset)
    reset_parser.add_argument("--job", "-j", required=True, help="Job name")
    reset_parser.add_argument("--symbol", "-s", required=True, help="Instrument symbol")

    # History
    history_parser = subparsers.add_parser("history", help="Show job run history")
    history_parser.set_defaults(func=cmd_history)
    history_parser.add_argument("--job", "-j", help="Filter by job name")
    history_parser.add_argument(
        "--limit", "-l", type=_positive_limit, default=20, help="Number of runs to show"
    )


def main() -> int:
    args = create_parser().parse_args()

    # Configure logging
    log_level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    # Dispatch to command handlers
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\nInterrupted")
        return 130
    except Exception as e:
        logger.error(f"Command failed: {e}")
        if args.verbose:
            raise
        return 1


def cmd_start(_args) -> int:
    """Start the scheduler daemon."""
    from lseg_toolkit.timeseries.scheduler.daemon import run_daemon

    print("Starting scheduler daemon...")
    run_daemon(foreground=True)
    return 0


def cmd_status(_args) -> int:
    """Show daemon status and scheduled jobs."""
    db_config = DatabaseConfig.from_env()

    with get_connection(config=db_config) as conn:
        jobs = get_enabled_jobs(conn)
        runs = get_recent_runs(conn, limit=5)

    print(f"\nEnabled jobs: {len(jobs)}")
    print("-" * 60)

    if jobs:
        print(f"{'Name':<25} {'Group':<20} {'Schedule':<15}")
        print("-" * 60)
        for job in jobs:
            print(
                f"{job['name']:<25} {job['instrument_group']:<20} "
                f"{job['schedule_cron']:<15}"
            )
    else:
        print("No jobs configured.")

    print("\nRecent runs:")
    print("-" * 60)

    if runs:
        print(f"{'Job':<20} {'Started':<20} {'Status':<10} {'Success':<8}")
        print("-" * 60)
        for run in runs:
            started = (
                run["started_at"].strftime("%Y-%m-%d %H:%M")
                if run["started_at"]
                else "N/A"
            )
            print(
                f"{run['job_name']:<20} {started:<20} {run['status']:<10} "
                f"{run['instruments_success'] or 0:<8}"
            )
    else:
        print("No recent runs.")

    return 0


def cmd_jobs(args) -> int:
    """List extraction jobs."""
    db_config = DatabaseConfig.from_env()

    with get_connection(config=db_config) as conn:
        rows = get_all_jobs(conn, enabled_only=not args.all)

    if not rows:
        print("No jobs found.")
        return 0

    print(
        f"\n{'Name':<25} {'Group':<20} {'Gran':<8} "
        f"{'Schedule':<15} {'Pri':<4} {'On':<3}"
    )
    print("-" * 80)

    for row in rows:
        enabled = "Y" if row["enabled"] else "N"
        print(
            f"{row['name']:<25} {row['instrument_group']:<20} "
            f"{row['granularity']:<8} {row['schedule_cron']:<15} "
            f"{row['priority']:<4} {enabled:<3}"
        )

    return 0


def cmd_groups(_args) -> int:
    """List available instrument groups."""
    groups = get_available_groups()

    print(f"\nAvailable instrument groups ({len(groups)}):")
    print("-" * 40)

    for group in groups:
        print(f"  {group}")

    return 0


def cmd_add_job(args) -> int:
    """Add a new extraction job."""
    job = JobDefinition(
        name=args.name,
        instrument_group=args.group,
        granularity=args.granularity,
        schedule=JobSchedule(cron=args.cron),
        description=args.description,
        priority=args.priority,
        lookback_days=args.lookback,
        max_chunk_days=args.chunk_days,
    )
    db_config = DatabaseConfig.from_env()
    with get_connection(config=db_config) as conn:
        # Check if job already exists
        existing = get_job_by_name(conn, args.name)
        if existing:
            print(f"Error: Job '{args.name}' already exists")
            return 1

        job_id = insert_job(conn, job)
        conn.commit()

    print(f"Created job '{args.name}' (id={job_id})")
    print(f"  Group: {args.group}")
    print(f"  Granularity: {args.granularity}")
    print(f"  Schedule: {args.cron}")
    print(f"  Priority: {args.priority}")

    return 0


def cmd_seed_ff_strip(_args) -> int:
    """Create the default FF strip jobs if they do not exist."""
    db_config = DatabaseConfig.from_env()

    with get_connection(config=db_config) as conn:
        results = ensure_ff_strip_jobs(conn)
        conn.commit()

    for name, action in results.items():
        print(f"{name}: {action}")

    created = sum(1 for action in results.values() if action == "created")
    print(
        f"\nFF strip jobs ready ({created} created, {len(results) - created} existing)"
    )
    return 0


def cmd_seed_rate_decision_modeling(args) -> int:
    """Create the default rate-decision-modeling jobs if they do not exist."""
    db_config = DatabaseConfig.from_env()

    if args.skip_eur_ois and args.include_eur_ois:
        print("Error: --skip-eur-ois and --include-eur-ois are mutually exclusive")
        return 1
    if args.skip_eur_ois:
        skip: bool | None = True
    elif args.include_eur_ois:
        skip = False
    else:
        skip = None

    with get_connection(config=db_config) as conn:
        results = ensure_rate_decision_jobs(conn, skip_eur_ois=skip)
        conn.commit()

    for name, action in results.items():
        print(f"{name}: {action}")

    created = sum(1 for a in results.values() if a == "created")
    existing = sum(1 for a in results.values() if a == "exists")
    skipped = sum(1 for a in results.values() if a == "skipped")
    print(
        f"\nRate-decision jobs ready ({created} created, "
        f"{existing} existing, {skipped} skipped)"
    )
    return 0


def cmd_set_enabled(args) -> int:
    """Enable or disable a job."""
    db_config = DatabaseConfig.from_env()

    with get_connection(config=db_config) as conn:
        job = get_job_by_name(conn, args.name)
        if not job:
            print(f"Error: Job '{args.name}' not found")
            return 1

        update_job_enabled(conn, job["id"], args.enabled)
        conn.commit()

    action = "Enabled" if args.enabled else "Disabled"
    print(f"{action} job '{args.name}'")
    return 0


def cmd_delete_job(args) -> int:
    """Delete a job."""
    db_config = DatabaseConfig.from_env()

    with get_connection(config=db_config) as conn:
        job = get_job_by_name(conn, args.name)
        if not job:
            print(f"Error: Job '{args.name}' not found")
            return 1

        if not args.force:
            confirm = input(f"Type '{args.name}' to confirm deletion: ")
            if confirm != args.name:
                print("Cancelled - job name did not match")
                return 0

        delete_job(conn, job["id"])
        conn.commit()

    print(f"Deleted job '{args.name}'")
    return 0


def cmd_run(args) -> int:
    """Run a job manually."""
    from lseg_toolkit.timeseries.client import LSEGDataClient
    from lseg_toolkit.timeseries.scheduler.jobs import run_job_now

    db_config = DatabaseConfig.from_env()
    config = SchedulerConfig.from_env()

    with get_connection(config=db_config) as conn:
        job = get_job_by_name(conn, args.name)
        if not job:
            print(f"Error: Job '{args.name}' not found")
            return 1

        print(f"Running job '{args.name}'...")
        with LSEGDataClient(config=config.client_config()) as client:
            result = run_job_now(conn, job["id"], client, config)

    print("\nJob completed:")
    print(f"  Status: {result.status}")
    print(
        f"  Instruments: {result.instruments_success}/"
        f"{result.instruments_total} success"
    )
    print(f"  Skipped: {result.instruments_skipped}")
    print(f"  Rows extracted: {result.rows_extracted}")

    if result.errors:
        print(f"\nErrors ({len(result.errors)}):")
        for err in result.errors[:10]:
            print(f"  - {err}")

    return 0 if result.status in ("completed", "partial") else 1


def cmd_state(args) -> int:
    """Show extraction state."""
    db_config = DatabaseConfig.from_env()

    with get_connection(config=db_config) as conn:
        job = None
        if args.job:
            job = get_job_by_name(conn, args.job)
            if not job:
                print(f"Error: Job '{args.job}' not found")
                return 1

        job_id = job["id"] if job else None
        if args.failed:
            rows = get_failed_instruments(conn, job_id)

            if not rows:
                print("No failed instruments.")
                return 0

            print(f"\n{'Job':<20} {'Symbol':<15} {'Failures':<8} {'Error':<40}")
            print("-" * 85)

            for row in rows:
                job_name = row.get("job_name", args.job or "N/A")
                error = (
                    (row["error_message"] or "")[:37] + "..."
                    if row.get("error_message") and len(row["error_message"]) > 40
                    else row.get("error_message", "")
                )
                print(
                    f"{job_name:<20} {row['symbol']:<15} "
                    f"{row['consecutive_failures']:<8} {error:<40}"
                )

        else:
            rows = get_state_summary(conn, job_id)

            if not rows:
                print("No state data yet.")
                return 0

            print(
                f"\n{'Job':<25} {'Instruments':<12} {'Healthy':<8} {'Last Success':<15}"
            )
            print("-" * 65)

            for row in rows:
                last = row["last_success"].isoformat() if row["last_success"] else "N/A"
                print(
                    f"{row['job_name']:<25} {row['instruments']:<12} "
                    f"{row['healthy']:<8} {last:<15}"
                )

    return 0


def cmd_reset(args) -> int:
    """Reset failure count for an instrument."""
    db_config = DatabaseConfig.from_env()

    with get_connection(config=db_config) as conn:
        job = get_job_by_name(conn, args.job)
        if not job:
            print(f"Error: Job '{args.job}' not found")
            return 1

        instrument_id = get_instrument_id(conn, args.symbol)
        if instrument_id is None:
            print(f"Error: Instrument '{args.symbol}' not found")
            return 1

        reset_instrument_failures(conn, job["id"], instrument_id)
        conn.commit()

    print(f"Reset failures for '{args.symbol}' in job '{args.job}'")
    return 0


def cmd_history(args) -> int:
    """Show job run history."""
    db_config = DatabaseConfig.from_env()

    with get_connection(config=db_config) as conn:
        job_id = None
        if args.job:
            job = get_job_by_name(conn, args.job)
            if not job:
                print(f"Error: Job '{args.job}' not found")
                return 1
            job_id = job["id"]

        runs = get_recent_runs(conn, job_id=job_id, limit=args.limit)

    if not runs:
        print("No run history.")
        return 0

    print(f"\n{'Job':<20} {'Started':<20} {'Status':<10} {'Success':<8} {'Rows':<10}")
    print("-" * 75)

    for run in runs:
        started = (
            run["started_at"].strftime("%Y-%m-%d %H:%M") if run["started_at"] else "N/A"
        )
        print(
            f"{run['job_name']:<20} {started:<20} {run['status']:<10} "
            f"{run['instruments_success'] or 0:<8} {run['rows_extracted'] or 0:<10}"
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
