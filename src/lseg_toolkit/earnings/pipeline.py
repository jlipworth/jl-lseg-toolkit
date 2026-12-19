"""
Main pipeline for earnings report generation.
"""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pandas as pd

from lseg_toolkit.client import LsegEquityClient
from lseg_toolkit.client._calculations import (
    DERIVED_FIELDS,
    ESTIMATE_FIELDS,
    NUMERIC_FIELDS,
    SECTOR,
    calculate_metrics,
    exclude_financial_metrics,
    normalized_sector,
    numeric,
)
from lseg_toolkit.constants import (
    EARNINGS_PIPELINE_MAX_WORKERS,
    MARKET_CAP_DIVISOR_MILLIONS,
    MAX_WORKERS,
)
from lseg_toolkit.earnings.config import EarningsConfig
from lseg_toolkit.excel import ExcelExporter
from lseg_toolkit.shared import calculate_sector_breakdown, calculate_summary_statistics


@contextmanager
def timer(description: str, verbose: bool = True):
    """Context manager to time code blocks."""
    start = time.time()
    yield
    elapsed = time.time() - start
    if verbose:
        print(f"  {description}: {elapsed:.2f}s")


COMPANY_COLUMNS = ["Company Common Name", SECTOR, "Price Close", "Company Market Cap"]
RATIO_COLUMNS = [
    "Company Common Name",
    SECTOR,
    *NUMERIC_FIELDS,
    *ESTIMATE_FIELDS,
    *DERIVED_FIELDS,
]
CONSENSUS_COLUMNS = [
    "Fiscal Period",
    "Revenue - Mean",
    "EBITDA - Mean",
    "Earnings Per Share - Mean",
]


def _by_instrument(data: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    """Select only report fields and coalesce duplicate rows per instrument."""
    if data is None or data.empty or "Instrument" not in data:
        return pd.DataFrame(index=pd.Index([], name="Instrument"))
    selected = data[["Instrument", *(c for c in columns if c in data)]].copy()
    if SECTOR in columns:
        selected[SECTOR] = normalized_sector(data)
    for col in ("Company Market Cap", "Price Close"):
        if col in selected:
            selected[col] = numeric(selected[col])
    return selected.groupby("Instrument", sort=False, observed=True).first()


class EarningsReportPipeline:
    """
    Pipeline for generating earnings reports.

    Orchestrates the data extraction, processing, and export workflow.
    """

    def __init__(self, config: EarningsConfig, client: LsegEquityClient | None = None):
        """
        Initialize earnings report pipeline.

        Args:
            config: Earnings report configuration
        """
        self.config = config
        self._owns_client = client is None
        self.client = LsegEquityClient(auto_open=False) if client is None else client

    def run(self) -> Path:
        """Own a session only for the duration of a self-managed run."""
        if self._owns_client:
            with self.client:
                return self._run()
        return self._run()

    def _run(self) -> Path:
        """
        Execute the full earnings report pipeline.

        Returns:
            Path to generated Excel report

        Workflow:
            1. Get index constituents with market cap filters
            2. Fetch earnings data for date range
            3. Get financial data (estimates, ratios, analyst targets)
            4. Process and transform data
            5. Export to multi-sheet Excel workbook
        """
        total_start = time.time()
        print(f"Generating earnings report for {self.config.index}...")
        print("\nPERFORMANCE PROFILE")
        print("=" * 80)

        # Step 1: Get universe of companies
        with timer("Step 1: Get index constituents"):
            tickers = self._get_universe()
        print(f"Found {len(tickers)} companies matching criteria\n")

        # Step 2: Fetch earnings and financial data
        with timer("Step 2: Fetch all data"):
            earnings_df = self._fetch_earnings_data(tickers)
        print(f"Retrieved {len(earnings_df)} earnings events\n")

        # Step 3: Process data
        with timer("Step 3: Process and transform data"):
            processed_df = self._process_data(earnings_df)

        # Step 4: Export to Excel
        with timer("Step 4: Export to Excel"):
            output_path = self._export_to_excel(processed_df)

        total_elapsed = time.time() - total_start
        print("=" * 80)
        print(f"TOTAL TIME: {total_elapsed:.2f}s")
        print("=" * 80)
        print(f"\nReport generated: {output_path}")

        return output_path

    def _get_universe(self) -> list[str]:
        """
        Get list of tickers matching index and market cap criteria.

        Returns:
            List of ticker symbols
        """
        return self.client.get_index_constituents(
            index=self.config.index,
            min_market_cap=self.config.min_market_cap,
            max_market_cap=self.config.max_market_cap,
        )

    def _fetch_earnings_data(self, tickers: list[str]) -> pd.DataFrame:
        """
        Fetch all required data for earnings report.

        Args:
            tickers: List of ticker symbols (all index constituents)

        Returns:
            DataFrame with comprehensive earnings and financial data
            (only for companies with earnings in the date range)
        """
        if not tickers:
            return pd.DataFrame(columns=["Instrument", "Event Start Date", SECTOR])
        # Step 1: Get earnings dates for all tickers (lightweight query)
        with timer("  → Fetch earnings dates/times (all constituents)"):
            earnings = self.client.get_earnings_data(
                tickers=tickers,
                start_date=self.config.start_date.strftime("%Y-%m-%d"),
                end_date=self.config.end_date.strftime("%Y-%m-%d"),
                convert_timezone=self.config.timezone,  # Add timezone conversion
            )

        # Step 2: Filter to only tickers with earnings in this period
        if earnings.empty:
            return earnings.reindex(
                columns=earnings.columns.union(
                    ["Instrument", "Event Start Date", SECTOR], sort=False
                )
            )

        earnings = earnings.dropna(subset=["Instrument"]).copy()
        if earnings.empty:
            return earnings
        earnings_tickers = earnings["Instrument"].unique().tolist()
        print(
            f"  {len(earnings_tickers)} companies have earnings "
            f"(vs {len(tickers)} total)"
        )

        snapshot_date = self.config.consensus_date.strftime("%Y-%m-%d")
        # Finish the parallel snapshot requests before the historical price pool
        # starts, so the two stages never compete for the SDK request budget.
        workers = min(EARNINGS_PIPELINE_MAX_WORKERS, MAX_WORKERS)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            ratios = executor.submit(
                self.client.get_financial_ratios,
                earnings_tickers,
                as_of_date=snapshot_date,
            )
            estimates = executor.submit(
                self._fetch_consensus, earnings_tickers, snapshot_date
            )
            snapshot = self._company_snapshot(
                ratios.result(), earnings, earnings_tickers, snapshot_date
            )
            enrichments = [snapshot]
            for period, frame in estimates.result().items():
                values = _by_instrument(frame, CONSENSUS_COLUMNS)
                enrichments.append(values.add_prefix(f"{period}_"))

        returns = self.client.get_since_last_earnings_return(
            earnings_tickers,
            as_of_date=snapshot_date,
            current_prices=snapshot.get("Price Close"),
        )
        enrichments.append(
            _by_instrument(
                returns,
                [
                    "Last Earnings Date",
                    "Price at Last Earnings",
                    "Since Last Earnings Return",
                ],
            )
        )

        # One many-to-one join preserves every event without multiplying rows.
        parts = [part for part in enrichments if not part.empty]
        earnings[SECTOR] = normalized_sector(earnings)
        if parts:
            details = pd.concat(parts, axis=1)
            for col in details.columns.intersection(earnings.columns):
                earnings[col] = earnings[col].fillna(
                    earnings["Instrument"].map(details.pop(col))
                )
            earnings = earnings.join(details, on="Instrument", validate="many_to_one")
        return earnings

    def _fetch_consensus(
        self, tickers: list[str], snapshot_date: str
    ) -> dict[str, pd.DataFrame]:
        """Use a single snapshot when the supplied client supports it."""
        periods = ("FQ1", "FY1")
        multi = getattr(self.client, "get_consensus_estimates_multi", None)
        if callable(multi):
            return multi(
                tickers, periods, as_of_date=snapshot_date, include_company_name=False
            )
        return {
            period: self.client.get_consensus_estimates(
                tickers, period, as_of_date=snapshot_date, include_company_name=False
            )
            for period in periods
        }

    def _company_snapshot(
        self,
        ratios: pd.DataFrame,
        earnings: pd.DataFrame,
        tickers: list[str],
        snapshot_date: str,
    ) -> pd.DataFrame:
        """Fill only gaps in the ratio snapshot and recalculate affected metrics."""
        snapshot = _by_instrument(ratios, RATIO_COLUMNS)
        needed = snapshot.reindex(index=tickers, columns=COMPANY_COLUMNS)
        if "Company Common Name" in earnings:
            names = earnings.groupby("Instrument")["Company Common Name"].first()
            needed["Company Common Name"] = needed["Company Common Name"].fillna(names)
        missing = needed.index[needed.isna().any(axis=1)].tolist()
        if missing:
            companies = self.client.get_company_data(missing, as_of_date=snapshot_date)
            fallback = _by_instrument(companies, COMPANY_COLUMNS)
            if not fallback.empty:
                snapshot = calculate_metrics(snapshot.combine_first(fallback))
        return snapshot

    def _process_data(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Process and transform raw data.

        Args:
            df: Raw data DataFrame

        Returns:
            Processed DataFrame ready for export
        """
        df = df.copy()
        df[SECTOR] = normalized_sector(df).fillna("Unknown")
        # The company fallback may have supplied a previously missing classification.
        exclude_financial_metrics(df)
        if "Company Market Cap" in df:
            df["Company Market Cap"] = numeric(df["Company Market Cap"])
        sort_cols = [SECTOR]
        if "Event Local Date" in df:
            sort_cols.append("Event Local Date")
        elif "Event Start Date" in df:
            sort_cols.append("Event Start Date")
        return df.sort_values(sort_cols, kind="stable")

    def _export_to_excel(self, df: pd.DataFrame) -> Path:
        """
        Export processed data to formatted Excel workbook.

        Args:
            df: Processed DataFrame

        Returns:
            Path to exported Excel file
        """
        # Generate output filename
        output_dir = Path(self.config.output_dir)
        output_dir.mkdir(exist_ok=True)

        filename = ExcelExporter.generate_filename(
            f"earnings_report_{self.config.index.lower()}"
        )
        output_path = output_dir / filename

        with ExcelExporter(output_path) as exporter:
            exporter.write_report(
                df,
                sector_col=SECTOR,
                params=self.config.to_dict(),
                statistics=self._calculate_statistics(df),
                sector_breakdown=self._calculate_sector_breakdown(df),
                timezone=self.config.timezone,
            )
        return output_path

    def _calculate_statistics(self, df: pd.DataFrame) -> dict[str, Any]:
        """Calculate summary statistics for report."""
        return calculate_summary_statistics(
            df.drop_duplicates("Instrument") if "Instrument" in df else df,
            sector_col=SECTOR,
            market_cap_col="Company Market Cap",
            market_cap_divisor=MARKET_CAP_DIVISOR_MILLIONS,
        )

    def _calculate_sector_breakdown(
        self, df: pd.DataFrame
    ) -> dict[str, dict[str, Any]]:
        """Calculate counts, percentages, and market cap statistics per sector."""
        return calculate_sector_breakdown(
            df.drop_duplicates("Instrument") if "Instrument" in df else df,
            sector_col=SECTOR,
            market_cap_col="Company Market Cap",
            market_cap_divisor=MARKET_CAP_DIVISOR_MILLIONS,
        )
