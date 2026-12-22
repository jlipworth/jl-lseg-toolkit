"""
Index constituent retrieval and management.

Handles fetching constituent lists for global indices with optional market cap filtering.
"""

import lseg.data as rd
import numpy as np
import pandas as pd

from ..constants import MARKET_CAP_DIVISOR_MILLIONS
from ..exceptions import DataRetrievalError, DataValidationError
from .company import snapshot_parameters

# Verified global indices available via LSEG API
AVAILABLE_INDICES = {
    # US Indices
    "SPX": {
        "name": "S&P 500",
        "region": "US",
        "description": "Large cap US equities - 500 companies",
    },
    "SPCY": {
        "name": "S&P SmallCap 600",
        "region": "US",
        "description": "Small cap US equities - 600 companies",
    },
    "NDX": {
        "name": "Nasdaq 100",
        "region": "US",
        "description": "Top 100 non-financial Nasdaq stocks",
    },
    "DJI": {
        "name": "Dow Jones Industrial Average",
        "region": "US",
        "description": "30 large cap US blue chip companies",
    },
    # European Indices
    "STOXX": {
        "name": "STOXX Europe 600",
        "region": "Europe",
        "description": "Broad European equity index - 600 companies",
    },
    "STOXX50E": {
        "name": "EURO STOXX 50",
        "region": "Europe",
        "description": "Blue chip Eurozone stocks - 50 companies",
    },
    "FTSE": {
        "name": "FTSE 100",
        "region": "UK",
        "description": "Top 100 companies on London Stock Exchange",
    },
    "GDAXI": {
        "name": "DAX",
        "region": "Germany",
        "description": "Top 40 German companies",
    },
    "FCHI": {
        "name": "CAC 40",
        "region": "France",
        "description": "Top 40 French companies",
    },
    "AEX": {
        "name": "AEX",
        "region": "Netherlands",
        "description": "Top 25 Dutch companies",
    },
    # Asian Indices
    "N225": {
        "name": "Nikkei 225",
        "region": "Japan",
        "description": "Top 225 Japanese companies",
    },
    "HSI": {
        "name": "Hang Seng",
        "region": "Hong Kong",
        "description": "Top Hong Kong companies",
    },
    # Other Regions
    "GSPTSE": {
        "name": "S&P/TSX Composite",
        "region": "Canada",
        "description": "Top Canadian companies - ~200 stocks",
    },
}


def get_available_indices() -> dict[str, dict[str, str]]:
    """
    Get list of commonly used indices available for querying.

    Returns:
        Dictionary mapping index codes to their details:
            {
                'SPX': {
                    'name': 'S&P 500',
                    'region': 'US',
                    'description': 'Large cap US equities'
                },
                ...
            }
    """
    return AVAILABLE_INDICES


def filter_universe(
    universe: list[str] | str,
    min_market_cap: float | None = None,
    max_market_cap: float | None = None,
    *,
    country: str | None = None,
    as_of_date: str | None = None,
) -> list[str]:
    """Filter RICs or a SCREEN expression using one dated snapshot. Bounds are millions."""
    fields = []
    if min_market_cap is not None or max_market_cap is not None:
        fields.append("TR.CompanyMarketCap")
    if country is not None:
        fields.append("TR.HQCountryCode")
    if isinstance(universe, list) and (not universe or not fields):
        return universe
    try:
        data = rd.get_data(
            universe=universe,
            fields=fields or ["TR.RIC"],
            parameters=snapshot_parameters(as_of_date),
        )
    except Exception as exc:
        raise DataRetrievalError(f"Universe filter retrieval failed: {exc}") from exc
    if data is None or data.empty:
        raise DataRetrievalError("No universe filter data returned")
    if "Instrument" not in data:
        raise DataValidationError("Missing Instrument in universe data")
    valid = data["Instrument"].notna()
    if isinstance(universe, list):
        valid &= data["Instrument"].isin(universe)
    if not valid.any():
        raise DataValidationError("No matching instruments in universe data")
    if "TR.CompanyMarketCap" in fields:
        if "Company Market Cap" not in data:
            raise DataValidationError("Missing Company Market Cap")
        caps = (
            pd.to_numeric(data["Company Market Cap"], errors="coerce")
            / MARKET_CAP_DIVISOR_MILLIONS
        )
        if not np.isfinite(caps).any():
            raise DataValidationError("No usable market caps")
        valid &= np.isfinite(caps)
        if min_market_cap is not None:
            valid &= caps >= min_market_cap
        if max_market_cap is not None:
            valid &= caps <= max_market_cap
    if country is not None:
        aliases = (
            "Country ISO Code of Headquarters",
            "Headquarters Country Code",
            "HQ Country Code",
            "Country Code",
        )
        col = next((name for name in aliases if name in data), None)
        if col is None:
            raise DataValidationError("Missing headquarters country code")
        codes = data[col].astype("string").str.strip().str.upper()
        if not codes.ne("").any():
            raise DataValidationError("No usable country codes")
        valid &= codes == country.upper()
    return data.loc[valid, "Instrument"].unique().tolist()


def get_index_constituents(
    index: str,
    min_market_cap: float | None = None,
    max_market_cap: float | None = None,
    *,
    country: str | None = None,
    as_of_date: str | None = None,
) -> list[str]:
    """Get index constituents with optional country and market cap (millions) filters."""
    index_ric = "." + index.strip().lstrip(".")
    try:
        df = rd.get_data(
            universe=index_ric,
            fields=["TR.IndexConstituentRIC"],
            parameters=snapshot_parameters(as_of_date),
        )
    except Exception as exc:
        raise DataRetrievalError(
            f"Failed to get constituents for index {index_ric}: {exc}"
        ) from exc
    if df is None or df.empty:
        return []
    if "Constituent RIC" not in df:
        raise DataValidationError("Missing Constituent RIC")
    rics = df["Constituent RIC"].dropna().unique().tolist()
    return filter_universe(
        rics, min_market_cap, max_market_cap, country=country, as_of_date=as_of_date
    )
