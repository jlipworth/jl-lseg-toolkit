"""
Company data retrieval.

Fetch company names, sectors, closing prices and market capitalizations.
"""

import lseg.data as rd
import pandas as pd

from ..exceptions import DataRetrievalError


def snapshot_parameters(as_of_date: str | None) -> dict[str, str] | None:
    """Use identical start and end dates for point-in-time SDK requests."""
    return {"SDate": as_of_date, "EDate": as_of_date} if as_of_date else None


def get_company_data(
    tickers: list[str], fields: list[str] | None = None, as_of_date: str | None = None
) -> pd.DataFrame:
    """
    Fetch basic company data for given tickers.

    Args:
        tickers: List of ticker symbols (RICs)
        fields: Optional list of specific fields to retrieve.
               If None, retrieves default set: name, sector, price, market cap
        as_of_date: Optional date string (YYYY-MM-DD) to get historical data

    Returns:
        DataFrame with columns:
            - Instrument: RIC ticker
            - Company Common Name: Company name
            - TRBC Economic Sector Name: Sector
            - Price Close: Share price (current or as of snapshot date)
            - Company Market Cap: Market capitalization (in actual value)

    Examples:
        >>> get_company_data(['AAPL.O', 'MSFT.O'])
        # Returns basic info for Apple and Microsoft

        >>> get_company_data(['AAPL.O'], as_of_date='2025-10-26')
        # Returns data as of October 26, 2025
    """
    if fields is None:
        # Default fields: basic company info
        fields = [
            "TR.CommonName",
            "TR.TRBCEconomicSector",
            "TR.PriceClose",
            "TR.CompanyMarketCap",
        ]

    labels = {
        "TR.CommonName": "Company Common Name",
        "TR.TRBCEconomicSector": "TRBC Economic Sector Name",
        "TR.PriceClose": "Price Close",
        "TR.CompanyMarketCap": "Company Market Cap",
        "TR.HQCountryCode": "Country ISO Code of Headquarters",
    }
    columns = ["Instrument", *(labels.get(f, f) for f in fields)]
    if not tickers:
        return pd.DataFrame(columns=columns)
    try:
        df = rd.get_data(
            universe=tickers,
            fields=fields,
            parameters=snapshot_parameters(as_of_date),
        )

        if df is None or df.empty:
            return pd.DataFrame(columns=columns)

        return df

    except Exception as e:
        raise DataRetrievalError(f"Failed to get company data: {e}") from e
