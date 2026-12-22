"""
Equity screener pipeline orchestration.

Handles the complete workflow:
1. Screen equities using LSEG screener API
2. Fetch detailed financial metrics
3. Process and calculate derived metrics
4. Export to formatted Excel workbook
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import lseg.data as rd
import pandas as pd

from ..client._calculations import (
    ESTIMATE_FIELDS,
    NUMERIC_FIELDS,
    SECTOR,
    calculate_metrics,
)
from ..client._snapshot import get_snapshot
from ..client.company import snapshot_parameters
from ..client.constituents import filter_universe
from ..client.financial import NTM_FIELDS, SNAPSHOT_FIELDS
from ..constants import MARKET_CAP_DIVISOR_MILLIONS
from ..excel import ExcelExporter
from ..exceptions import DataRetrievalError, DataValidationError
from ..shared import calculate_sector_breakdown, calculate_summary_statistics
from ..shared.pipeline import ReportPipeline
from .config import EquityScreenerConfig

logger = logging.getLogger(__name__)


class EquityScreenerPipeline(ReportPipeline[EquityScreenerConfig]):
    """
    Main pipeline for equity screening workflow.

    Orchestrates screening, data fetching, processing, and export.
    """

    @property
    def _screen_date(self) -> str:
        """The config resolves an omitted date to today's date during initialization."""
        assert self.config.screen_date is not None
        return self.config.screen_date

    def _run(self) -> Path:
        """
        Execute the complete screening pipeline.

        Returns:
            Path to the exported Excel file

        Raises:
            RuntimeError: If screening or data fetching fails
        """
        print(f"\n{'=' * 80}")
        print("EQUITY SCREENER PIPELINE")
        print(f"{'=' * 80}\n")

        # Display configuration
        print("Configuration:")
        for key, value in self.config.to_dict().items():
            print(f"  {key}: {value}")
        print()

        # Step 1: Run screener
        print("Step 1: Running equity screener...")
        rics = self._run_screener()

        if not rics:
            raise DataValidationError("No stocks found matching screening criteria")

        print(f"Found {len(rics)} stocks matching criteria\n")

        print("Step 2: Fetching financial metrics and activism campaign data...")
        with ThreadPoolExecutor(max_workers=2) as executor:
            financials = executor.submit(self._fetch_financial_data, rics)
            activism = executor.submit(self._fetch_activism_data, rics)
            df = financials.result()
            if df.empty:
                raise DataRetrievalError("Failed to fetch financial data")
            activism_df = activism.result()

        print(f"Retrieved data for {len(df)} stocks\n")

        # Step 3: Process data
        print("Step 3: Processing and calculating metrics...")
        df = self._process_data(df, activism_df)
        print("Data processing complete\n")

        # Step 4: Export to Excel
        print("Step 4: Exporting to Excel...")
        output_path = self._export_to_excel(df)
        print(f"Export complete: {output_path}\n")

        print(f"{'=' * 80}")
        print("SCREENING COMPLETE")
        print(f"{'=' * 80}")
        print(f"\nTotal stocks: {len(df)}")
        print(f"Sectors: {df['Sector'].nunique()}")
        print(f"Output file: {output_path}\n")

        return output_path

    def _run_screener(self) -> list[str]:
        """
        Run LSEG screener to get list of RICs matching criteria.

        Uses either index constituents or country-based screening.

        Returns:
            List of RICs (ticker symbols)
        """
        if self.config.index is not None:
            return self.client.get_index_constituents(
                index=self.config.index,
                min_market_cap=self.config.min_mkt_cap,
                max_market_cap=self.config.max_mkt_cap,
                country=self.config.country,
                as_of_date=self._screen_date,
            )

        # Leave other countries on the server, then check the country at the
        # screen date. Caps are only filtered here: a dated cap inside SCREEN
        # took 28 seconds and let through names below the bound.
        terms = ["U(IN(Equity(active,public,primary)))"]
        if self.config.country is not None:
            terms.append(f'IN(TR.HQCountryCode,"{self.config.country}")')
        return filter_universe(
            f"SCREEN({','.join(terms)})",
            self.config.min_mkt_cap,
            self.config.max_mkt_cap,
            country=self.config.country,
            as_of_date=self._screen_date,
        )

    def _fetch_financial_data(self, rics: list[str]) -> pd.DataFrame:
        """
        Fetch detailed financial metrics for screened stocks.

        Args:
            rics: List of RIC ticker symbols

        Returns:
            DataFrame with financial data
        """
        fields = [
            "TR.CommonName",
            *SNAPSHOT_FIELDS,
            *NTM_FIELDS,
            "TR.F.LEVEREDFOCF(Period=LTM)",
        ]

        try:
            df = get_snapshot(rics, fields, snapshot_parameters(self._screen_date))

            if df is None or df.empty:
                return pd.DataFrame(
                    columns=[
                        "Instrument",
                        "Company Common Name",
                        SECTOR,
                        *NUMERIC_FIELDS,
                        *ESTIMATE_FIELDS,
                        "Free Cash Flow",
                    ]
                )

            return df

        except Exception as e:
            raise DataRetrievalError(f"Failed to fetch financial data: {e}") from e

    def _fetch_activism_data(self, rics: list[str]) -> pd.DataFrame:
        """
        Fetch activist campaign data for stocks.

        Args:
            rics: List of RIC ticker symbols

        Returns:
            DataFrame with activism dates (empty if unavailable)
        """
        empty = pd.DataFrame(columns=["Instrument", "Latest Activism Date"])
        try:
            data = rd.get_data(
                universe=rics,
                fields=["TR.PFAnnDate"],
                parameters={"EDate": self._screen_date},
            )
            if data is None or data.empty:
                return empty
            dates = (
                pd.to_datetime(
                    data["Campaign Announcement Date"],
                    format="mixed",
                    utc=True,
                    errors="coerce",
                )
                .dt.tz_localize(None)
                .dt.normalize()
            )
            dates = dates.where(dates <= pd.Timestamp(self._screen_date))
            return (
                dates.groupby(data["Instrument"], sort=False)
                .max()
                .dropna()
                .rename("Latest Activism Date")
                .reset_index()
            )
        except Exception as e:
            logger.warning(f"Activism data retrieval failed (non-critical): {e}")
            return empty

    def _process_data(
        self, df: pd.DataFrame, activism_df: pd.DataFrame
    ) -> pd.DataFrame:
        """Calculate metrics before converting raw capitalization to millions."""
        df = calculate_metrics(df)
        df[SECTOR] = df[SECTOR].fillna("Unknown")

        # Rename columns for clarity
        df = df.rename(
            columns={
                "Instrument": "RIC",
                "Company Common Name": "Company Name",
                "TRBC Economic Sector Name": "Sector",
                "Company Market Cap": "Mkt Cap ($M)",
                "P/E (Daily Time Series Ratio)": "P/E LTM",
                "Enterprise Value To EBITDA (Daily Time Series Ratio)": "EV/EBITDA LTM",
                "Price To Book Value Per Share (Daily Time Series Ratio)": "P/B",
                # Performance metrics
                "1 Month Total Return": "1 Mo Return (%)",
                "3 Month Total Return": "3 Mo Return (%)",
                "6 Month Total Return": "6 Mo Return (%)",
                "YTD Total Return": "YTD Return (%)",
                "1 Year Total Return": "1 Yr Return (%)",
                "Dividend Yield": "Dividend Yield LTM (%)",
                "Price / Intrinsic Value": "StarMine P/IV",
                "Price Close": "Share Price",
            }
        )

        # Convert market cap to millions
        if "Mkt Cap ($M)" in df.columns:
            df["Mkt Cap ($M)"] = (
                df["Mkt Cap ($M)"] / MARKET_CAP_DIVISOR_MILLIONS
            ).round(2)

        # Merge activism data
        if not activism_df.empty:
            df = df.merge(
                activism_df,
                left_on="RIC",
                right_on="Instrument",
                how="left",
                validate="many_to_one",
            )
            df = df.drop(columns=["Instrument"], errors="ignore")
        else:
            df["Latest Activism Date"] = None

        # Drop intermediate calculation columns
        cols_to_drop = [
            "Earnings Per Share - Mean",
            "EBITDA - Mean",
            "Free Cash Flow",
            "Net Debt",
            "Enterprise Value",
            "Total Debt",
            "Cash and Short Term Investments",
        ]
        df = df.drop(
            columns=[col for col in cols_to_drop if col in df.columns], errors="ignore"
        )

        # Sort by sector and company name
        if "Sector" in df.columns and "Company Name" in df.columns:
            df = df.sort_values(["Sector", "Company Name"])

        return df

    def _export_to_excel(self, df: pd.DataFrame) -> Path:
        """
        Export data to formatted Excel workbook.

        Args:
            df: Processed data

        Returns:
            Path to Excel file
        """
        # Generate output filename
        output_dir = Path(self.config.output_dir)
        output_dir.mkdir(exist_ok=True)

        # Use a single YYYYMMDD date stamp in the filename.
        date_str = self._screen_date.replace("-", "")
        filename = f"equity_screener_{date_str}.xlsx"
        output_path = output_dir / filename

        export_columns = [
            "RIC",
            "Company Name",
            "Mkt Cap ($M)",
            "P/E LTM",
            "P/E NTM",
            "EV/EBITDA LTM",
            "EV/EBITDA NTM",
            "P/FCF LTM",
            "P/B",
            "Net Debt % of EV",
            "Net Debt to EBITDA NTM",
            # Performance metrics
            "1 Mo Return (%)",
            "3 Mo Return (%)",
            "6 Mo Return (%)",
            "YTD Return (%)",
            "1 Yr Return (%)",
            "Dividend Yield LTM (%)",
            "StarMine P/IV",
            "Share Price",
            "Latest Activism Date",
        ]
        with ExcelExporter(output_path) as exporter:
            exporter.write_report(
                df,
                sector_col="Sector",
                params=self.config.to_dict(),
                statistics=self._calculate_statistics(df),
                sector_breakdown=self._calculate_sector_breakdown(df),
                report_title="Equity Screener Summary",
                screener_columns=export_columns,
            )
        return output_path

    def _calculate_statistics(self, df: pd.DataFrame) -> dict[str, Any]:
        """Calculate summary statistics."""
        return calculate_summary_statistics(
            df,
            sector_col="Sector",
            market_cap_col="Mkt Cap ($M)",
            market_cap_divisor=1.0,  # Already in millions
        )

    def _calculate_sector_breakdown(
        self, df: pd.DataFrame
    ) -> dict[str, dict[str, Any]]:
        """Calculate sector breakdown with counts and market cap statistics."""
        return calculate_sector_breakdown(
            df,
            sector_col="Sector",
            market_cap_col="Mkt Cap ($M)",
            market_cap_divisor=1.0,  # Already in millions
        )
