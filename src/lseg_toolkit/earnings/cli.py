"""
Command-line interface for earnings report generation.
"""

import argparse
import sys

from lseg_toolkit.client import LsegEquityClient
from lseg_toolkit.earnings.config import EarningsConfig, get_date_range_for_timeframe
from lseg_toolkit.earnings.pipeline import EarningsReportPipeline
from lseg_toolkit.shared.cli import parse_date

from ..client._cli import add_report_options, list_indices, report_errors


def main():
    """Main CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Generate earnings report from LSEG data",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # This week's S&P 500 earnings (default)
  lseg-earnings

  # Nasdaq 100 earnings for next week
  lseg-earnings --index NDX --timeframe next-week

  # DAX earnings for a specific date range
  lseg-earnings --index DAX --start-date 2025-11-01 --end-date 2025-11-07

  # With market cap filter (millions of CCY)
  lseg-earnings --min-cap 10000 --max-cap 50000

  # List all available indices
  lseg-earnings --list-indices
        """,
    )

    add_report_options(parser)

    # Time frame selection (mutually exclusive with explicit dates)
    time_group = parser.add_mutually_exclusive_group()

    time_group.add_argument(
        "--timeframe",
        choices=["today", "tomorrow", "week", "next-week", "month"],
        help="Predefined time frame (overrides start/end dates)",
    )

    time_group.add_argument(
        "--start-date",
        type=parse_date,
        help="Start date (YYYY-MM-DD). Defaults to a single day without --end-date.",
    )

    parser.add_argument(
        "--end-date",
        type=parse_date,
        help="End date for earnings (YYYY-MM-DD, requires --start-date)",
    )

    # Timezone
    parser.add_argument(
        "--timezone",
        default="US/Eastern",
        help="Timezone for earnings times [default: US/Eastern]",
    )

    args = parser.parse_args()

    # Handle special actions
    if args.list_indices:
        list_indices()
        sys.exit(0)

    # Validate date arguments
    if args.end_date and not args.start_date and not args.timeframe:
        parser.error("--end-date requires --start-date")

    # Determine date range
    if args.timeframe:
        start_date, end_date = get_date_range_for_timeframe(args.timeframe)
    elif args.start_date:
        start_date = args.start_date
        end_date = args.end_date if args.end_date else args.start_date
    else:
        # Default: current week
        start_date, end_date = get_date_range_for_timeframe("week")

    # Validate index
    available_indices = LsegEquityClient.get_available_indices()
    if args.index.upper() not in available_indices:
        print(f"\nWarning: '{args.index}' not in standard index list.")
        print("It may still work if it's a valid LSEG index symbol.")
        print("Use --list-indices to see all supported indices.\n")

    with report_errors("Report generation"):
        config = EarningsConfig(
            index=args.index.upper(),
            min_market_cap=args.min_cap,
            max_market_cap=args.max_cap,
            start_date=start_date,
            end_date=end_date,
            timezone=args.timezone,
            output_dir=args.output_dir,
        )

        # Display configuration
        print("=" * 80)
        print("EARNINGS REPORT CONFIGURATION")
        print("=" * 80)
        print(f"Index:        {config.index}")
        if config.min_market_cap or config.max_market_cap:
            min_cap = (
                f"${config.min_market_cap:,.0f}M"
                if config.min_market_cap
                else "No limit"
            )
            max_cap = (
                f"${config.max_market_cap:,.0f}M"
                if config.max_market_cap
                else "No limit"
            )
            print(f"Market Cap:   {min_cap} to {max_cap}")
        print(
            f"Date Range:   {config.start_date:%Y-%m-%d} to {config.end_date:%Y-%m-%d}"
        )
        print(f"Timezone:     {config.timezone}")
        print(f"Output Dir:   {config.output_dir}")
        print("=" * 80)
        print()

        pipeline = EarningsReportPipeline(config)
        output_path = pipeline.run()
        print(f"\n{'=' * 80}")
        print("SUCCESS!")
        print(f"{'=' * 80}")
        print(f"Report saved to: {output_path}")


if __name__ == "__main__":
    main()
