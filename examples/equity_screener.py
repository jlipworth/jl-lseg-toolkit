#!/usr/bin/env python3
"""
Screen US large-cap stocks with financial metrics.

This example demonstrates:
- Using the equity screener pipeline programmatically
- Filtering by market cap
- Exporting an Excel workbook with sector-based sheets

Usage:
    uv run python examples/equity_screener.py

Output:
    exports/equity_screen_<index>_<date>_<timestamp>.xlsx
"""

from lseg_toolkit.equity_screener.config import EquityScreenerConfig
from lseg_toolkit.equity_screener.pipeline import EquityScreenerPipeline


def main() -> None:
    config = EquityScreenerConfig(
        index="SPX",  # S&P 500
        min_mkt_cap=50_000,  # $50B+ large caps
        country="US",  # US stocks only
        # screen_date="2024-12-31",  # Uncomment for historical snapshot
    )

    print(f"Running equity screener for {config.index}...")
    print(f"Min market cap: ${config.min_mkt_cap:,}M")

    output_path = EquityScreenerPipeline(config).run()
    print(f"\nReport saved to: {output_path}")


if __name__ == "__main__":
    main()
