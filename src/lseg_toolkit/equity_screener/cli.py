"""
Command-line interface for equity screener.

Provides user-friendly CLI for running equity screens with customizable parameters.
"""

import argparse
import sys

from ..client._cli import add_report_options, list_indices, report_errors
from .config import EquityScreenerConfig
from .pipeline import EquityScreenerPipeline


def create_parser() -> argparse.ArgumentParser:
    """
    Create argument parser for equity screener CLI.

    Returns:
        Configured ArgumentParser
    """
    parser = argparse.ArgumentParser(
        prog="lseg-screener",
        description="Screen US equities based on market cap and financial criteria",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s                                   # S&P 500, US stocks, no cap filter
  %(prog)s --list-indices                     # List all available indices
  %(prog)s --index NDX                        # Nasdaq 100 constituents
  %(prog)s --index FTSE --country GB          # FTSE 100 UK stocks only
  %(prog)s --no-index --country CA            # All Canadian stocks (no index filter)
  %(prog)s --no-index --no-country            # Global stocks (no filters)
  %(prog)s --min-cap 10000 --max-cap 50000    # S&P 500 large-caps ($10B-$50B)
  %(prog)s --index NDX --min-cap 100000       # Nasdaq 100 mega-caps ($100B+)
  %(prog)s --date 2024-12-31                  # Historical screen

Index examples:
  --index SPX                        # S&P 500 (default)
  --index NDX                        # Nasdaq 100
  --index DJI                        # Dow Jones
  --index FTSE                       # FTSE 100 (UK)
  --index N225                       # Nikkei 225 (Japan)
  --no-index                         # No index filter

Country examples:
  --country US                       # US headquarters (default)
  --country GB                       # UK headquarters
  --country CA                       # Canada headquarters
  --no-country                       # All countries

Screening criteria:
  - Equity type: Active, public, primary listings (always applied)
  - Index: Defaults to SPX (S&P 500), can be changed or disabled
  - Country: Defaults to US, can be changed or disabled
  - Market cap: No restrictions by default

Financial metrics included:
  - Valuation: P/E (LTM & NTM), EV/EBITDA (LTM & NTM), P/B, P/FCF
  - Leverage: Net Debt / EBITDA, Net Debt %% of EV
  - Performance: 1Y Total Return, Dividend Yield
  - Analyst: StarMine Price to Intrinsic Value
  - Activism: Latest campaign announcement date

Output:
  - Excel workbook with summary + sector worksheets
  - Date-stamped filename (equity_screener_YYYYMMDD.xlsx)
  - Summary sheet: sector breakdown with statistics
  - Sector sheets: detailed financial metrics per stock
        """,
    )

    # Date argument
    parser.add_argument(
        "screen_date",
        nargs="?",
        default=None,
        help="Screening date in YYYY-MM-DD format (default: today)",
    )

    parser.add_argument(
        "--date",
        "-d",
        dest="screen_date_flag",
        help="Screening date in YYYY-MM-DD format (alternative to positional argument)",
    )

    add_report_options(parser, screener=True)

    parser.add_argument(
        "--no-index",
        action="store_true",
        help="Disable index filtering (screen entire market)",
    )

    # Country filter
    parser.add_argument(
        "--country",
        "-c",
        dest="country",
        default="US",
        help=(
            "Country code for headquarters filter (e.g., US, GB, CA). "
            "Default: US. Use --no-country to disable."
        ),
    )

    parser.add_argument(
        "--no-country",
        action="store_true",
        help="Disable country filtering (all countries)",
    )

    return parser


def main():
    """Main entry point for equity screener CLI."""
    args = create_parser().parse_args()
    if args.list_indices:
        list_indices("lseg-screener")
        sys.exit(0)

    with report_errors("Screening"):
        config = EquityScreenerConfig(
            screen_date=args.screen_date_flag or args.screen_date,
            index=None if args.no_index else args.index,
            country=None if args.no_country else args.country,
            min_mkt_cap=args.min_mkt_cap,
            max_mkt_cap=args.max_mkt_cap,
            output_dir=args.output_dir,
        )
        pipeline = EquityScreenerPipeline(config)
        output_path = pipeline.run()

        print("Screening complete!")
        print(f"  Results exported to: {output_path}")


if __name__ == "__main__":
    main()
