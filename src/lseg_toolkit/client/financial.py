"""
Financial ratios and valuation metrics retrieval.

Handles fetching comprehensive financial data including valuation ratios,
debt metrics, performance indicators, and analyst metrics.
"""

import logging

import lseg.data as rd
import pandas as pd

from ..constants import TWO_YEARS_DAYS
from ..exceptions import DataRetrievalError
from ._calculations import (
    DERIVED_FIELDS,
    ESTIMATE_FIELDS,
    NUMERIC_FIELDS,
    RETURN_DAYS,
    SECTOR,
    calculate_metrics,
)
from .company import snapshot_parameters

logger = logging.getLogger(__name__)

# Both reports use the same dated valuation and performance inputs.
SNAPSHOT_FIELDS = (
    "TR.TRBCEconomicSector",
    "TR.CompanyMarketCap",
    "TR.PriceClose",
    "TR.PE",
    "TR.EVToEBITDA",
    "TR.PriceToBVPerShare",
    "TR.TotalDebt",
    "TR.CashAndSTInvestments",
    "TR.TotalReturn1Mo",
    "TR.TotalReturn3Mo",
    "TR.TotalReturn6Mo",
    "TR.TotalReturnYTD",
    "TR.TotalReturn1Yr",
    "TR.DividendYield",
    "TR.IVPriceToIntrinsicValue",
)
NTM_FIELDS = ("TR.EPSMean(Period=NTM)", "TR.EBITDAMean(Period=NTM)")


def _add_two_year_returns(
    df: pd.DataFrame, tickers: list[str], start: str, end: str
) -> None:
    """Retry the custom range if the SDK omitted the inline return."""
    try:
        returns = rd.get_data(
            universe=tickers,
            fields=["TR.TotalReturn"],
            parameters={"SDate": start, "EDate": end},
        )
        if returns is not None and "Total Return" in returns:
            lookup = returns.drop_duplicates("Instrument").set_index("Instrument")
            df["2 Year Total Return"] = df["Instrument"].map(lookup["Total Return"])
    except Exception as exc:
        logger.warning("Could not calculate 2-year returns: %s", exc)


def _mask_pre_ipo_returns(df: pd.DataFrame, reference: pd.Timestamp) -> None:
    """Exclude return periods that extend before the company went public."""
    if "IPO Date" not in df:
        return
    ipo = pd.to_datetime(df["IPO Date"], errors="coerce", utc=True, format="mixed")
    df["IPO Date"] = ipo.dt.tz_localize(None).dt.normalize()
    age_days = (reference - df["IPO Date"]).dt.days
    for name, days in RETURN_DAYS.items():
        if name in df:
            df.loc[age_days < days, name] = pd.NA


def get_financial_ratios(
    tickers: list[str], include_estimates: bool = True, as_of_date: str | None = None
) -> pd.DataFrame:
    """Fetch valuation, debt and performance metrics for a dated or live snapshot.

    Forward ratios use optional next-twelve-month (NTM) estimates. Derived
    debt and cash flow metrics use historical inputs and exclude financials.
    """
    fields = [
        *SNAPSHOT_FIELDS,
        "TR.CashFromOperatingActivities",
        "TR.CapitalExpenditures",
        "TR.IPODate",
        "TR.TotalReturn3Yr",
        "TR.TotalReturn5Yr",
    ]
    columns = ["Instrument", SECTOR, "IPO Date", *NUMERIC_FIELDS, *DERIVED_FIELDS]
    if include_estimates:
        fields.extend(NTM_FIELDS)
        columns.extend(ESTIMATE_FIELDS)
    else:
        columns = [c for c in columns if not c.endswith("NTM")]
    if not tickers:
        return pd.DataFrame(columns=columns)

    try:
        reference = pd.Timestamp(as_of_date or "today").normalize().tz_localize(None)
        end = reference.strftime("%Y-%m-%d")
        two_yr_start = (reference - pd.Timedelta(days=TWO_YEARS_DAYS)).strftime(
            "%Y-%m-%d"
        )
        fields.append(f"TR.TotalReturn(SDate={two_yr_start},EDate={end})")
        df = rd.get_data(
            universe=tickers,
            fields=fields,
            parameters=snapshot_parameters(end if as_of_date else None),
        )
        if df is None or df.empty:
            return pd.DataFrame(columns=columns)

        if "Total Return" in df:
            df = df.rename(columns={"Total Return": "2 Year Total Return"})
        else:
            _add_two_year_returns(df, tickers, two_yr_start, end)
        df = calculate_metrics(df)
        _mask_pre_ipo_returns(df, reference)
        return df
    except Exception as e:
        raise DataRetrievalError(f"Failed to get financial ratios: {e}") from e
