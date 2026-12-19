#!/usr/bin/env python3
"""
Generate an earnings report for Nasdaq 100.

This example demonstrates:
- Using the earnings pipeline programmatically
- Configuring report parameters
- Exporting to Excel

Usage:
    uv run python examples/earnings_report.py

Output:
    exports/earnings_report_<index>_<start>_to_<end>.xlsx
"""

from lseg_toolkit.earnings.config import EarningsConfig, get_date_range_for_timeframe
from lseg_toolkit.earnings.pipeline import EarningsReportPipeline


def main() -> None:
    start_date, end_date = get_date_range_for_timeframe("week")
    config = EarningsConfig(
        index="NDX",  # Nasdaq 100
        start_date=start_date,
        end_date=end_date,
        min_market_cap=10_000,  # $10B minimum
        timezone="US/Eastern",  # Convert times to Eastern
    )

    print(f"Generating earnings report for {config.index}...")
    print(f"Date range: {config.start_date:%Y-%m-%d} to {config.end_date:%Y-%m-%d}")
    print(f"Min market cap: ${config.min_market_cap:,}M")

    output_path = EarningsReportPipeline(config).run()
    print(f"\nReport saved to: {output_path}")


if __name__ == "__main__":
    main()
