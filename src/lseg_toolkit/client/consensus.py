"""
Consensus estimates retrieval.

Handles fetching analyst consensus estimates for revenue, EBITDA, and EPS
across various time periods.
"""

import lseg.data as rd
import pandas as pd

from ..exceptions import ConfigurationError, DataRetrievalError
from .company import snapshot_parameters


def _calculate_fiscal_period_label_simple(
    period_end_date: pd.Timestamp, period_type: str | None = None
) -> str:
    """Label a requested fiscal year or calendar quarter by its end date."""
    if pd.isna(period_end_date):
        return "N/A"
    if period_type and period_type.startswith("FY"):
        return f"FY{period_end_date.year}"
    if period_end_date.is_quarter_end:
        if period_type is None and period_end_date.quarter == 4:
            return f"FY{period_end_date.year}"
        return f"Q{period_end_date.quarter} {period_end_date.year}"
    return period_end_date.strftime("%b %Y")


PERIODS = ("NTM", "FY1", "FY2", "FQ1", "FQ2")
MEAN_COLUMNS = ["Revenue - Mean", "EBITDA - Mean", "Earnings Per Share - Mean"]


def _validate_period(period: str) -> None:
    if period not in PERIODS:
        raise ConfigurationError(
            f"Invalid period: {period}. Must be one of: {list(PERIODS)}"
        )


def _label_period(df: pd.DataFrame, period: str) -> pd.DataFrame:
    if period != "NTM" and "Period End Date" in df:
        df["Period End Date"] = pd.to_datetime(df["Period End Date"], errors="coerce")
        df["Fiscal Period"] = df["Period End Date"].apply(
            _calculate_fiscal_period_label_simple, period_type=period
        )
    return df


def get_consensus_estimates(
    tickers: list[str],
    period: str = "NTM",
    as_of_date: str | None = None,
    *,
    include_company_name: bool = True,
) -> pd.DataFrame:
    """Fetch revenue, EBITDA and EPS estimates for a dated or live snapshot.

    FY1/FY2 and FQ1/FQ2 include period end dates and fiscal labels. NTM is
    rolling. Reports that already have names can omit the common-name field.
    """
    _validate_period(period)

    revenue = f"TR.RevenueMean(Period={period})"
    fields = ["TR.CommonName"] if include_company_name else []
    fields.append(revenue)
    if period != "NTM":
        fields.append(f"{revenue}.periodenddate")
    fields.extend([f"TR.EBITDAMean(Period={period})", f"TR.EPSMean(Period={period})"])

    try:
        df = (
            rd.get_data(
                universe=tickers,
                fields=fields,
                parameters=snapshot_parameters(as_of_date),
            )
            if tickers
            else None
        )
        if df is None or df.empty:
            columns = ["Instrument"]
            if include_company_name:
                columns.append("Company Common Name")
            columns.extend(MEAN_COLUMNS)
            if period != "NTM":
                columns.extend(["Period End Date", "Fiscal Period"])
            return pd.DataFrame(columns=columns)

        return _label_period(df, period)
    except Exception as e:
        raise DataRetrievalError(f"Failed to get consensus estimates: {e}") from e


def get_consensus_estimates_multi(
    tickers: list[str],
    periods: tuple[str, ...] = ("FQ1", "FY1"),
    as_of_date: str | None = None,
    *,
    include_company_name: bool = True,
) -> dict[str, pd.DataFrame]:
    """Fetch several periods together, checking the SDK's duplicate headers."""
    if not periods:
        return {}
    fields = ["TR.CommonName"] if include_company_name else []
    shared = (
        ["Instrument", "Company Common Name"]
        if include_company_name
        else ["Instrument"]
    )
    block = [*MEAN_COLUMNS, "Period End Date"]
    for period in periods:
        _validate_period(period)
        eps = f"TR.EPSMean(Period={period})"
        fields.extend(
            [
                f"TR.RevenueMean(Period={period})",
                f"TR.EBITDAMean(Period={period})",
                eps,
                f"{eps}.periodenddate",
            ]
        )

    try:
        df = (
            rd.get_data(
                universe=tickers,
                fields=fields,
                parameters=snapshot_parameters(as_of_date),
            )
            if tickers
            else None
        )
    except Exception as e:
        raise DataRetrievalError(f"Failed to get consensus estimates: {e}") from e

    if df is None or df.empty:
        # The single-period call describes an empty result without a request.
        return {
            period: get_consensus_estimates(
                [], period, as_of_date, include_company_name=include_company_name
            )
            for period in periods
        }

    # A missing or reordered field would shift values into the wrong period.
    expected = pd.Index(shared + block * len(periods))
    if not isinstance(df, pd.DataFrame) or not df.columns.equals(expected):
        return {
            period: get_consensus_estimates(
                tickers, period, as_of_date, include_company_name=include_company_name
            )
            for period in periods
        }

    results = {}
    for i, period in enumerate(periods):
        start = len(shared) + i * len(block)
        # Rolling NTM estimates have no fiscal period in the single-period API.
        width = len(MEAN_COLUMNS) if period == "NTM" else len(block)
        frame = df.iloc[:, [*range(len(shared)), *range(start, start + width)]].copy()
        results[period] = _label_period(frame, period)
    return results
