"""
Bond basis data extractor.

Extracts prerequisite data for bond basis analysis:
- Futures prices (continuous and discrete contracts)
- Deliverable bond prices (via CUSIP RICs)
- Repo rates
- Returns data and component errors for downstream processing
"""

from __future__ import annotations

import inspect
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING

import pandas as pd

from lseg_toolkit.timeseries.client import LSEGDataClient

if TYPE_CHECKING:
    from typing import Any

    import psycopg

from lseg_toolkit.timeseries.constants import (
    FUTURES_MONTH_TO_INT,
    QUARTERLY_MONTH_CODES,
    USD_REPO_RICS,
)
from lseg_toolkit.timeseries.fetch import _fetch_raw_histories

logger = logging.getLogger(__name__)


_BOND_FIELDS = ["BID", "ASK", "MID_YLD_1", "ACCR_INT", "MOD_DURTN"]
_REPO_FIELDS = ["BID", "ASK", "MID_PRICE"]
_REPO_RICS = {tenor: USD_REPO_RICS[tenor] for tenor in ("ON", "1W", "1M", "2M", "3M")}
_REPO_RICS["SOFR"] = "USDSOFR="

# Treasury futures mapping: LSEG root -> CME symbol
TREASURY_FUTURES = {
    "TU": {"cme": "ZT", "name": "2-Year T-Note", "deliverable_chain": "0#TUc1=DLV"},
    "FV": {"cme": "ZF", "name": "5-Year T-Note", "deliverable_chain": "0#FVc1=DLV"},
    "TY": {"cme": "ZN", "name": "10-Year T-Note", "deliverable_chain": "0#TYc1=DLV"},
    "TN": {"cme": "TN", "name": "Ultra 10-Year", "deliverable_chain": "0#TNc1=DLV"},
    "US": {"cme": "ZB", "name": "T-Bond", "deliverable_chain": "0#USc1=DLV"},
    "UB": {"cme": "UB", "name": "Ultra T-Bond", "deliverable_chain": "0#UBc1=DLV"},
}

# Quarterly contract months for treasuries (from shared constants)
CONTRACT_MONTHS = list(QUARTERLY_MONTH_CODES)  # ["H", "M", "U", "Z"]

# Month code to calendar month mapping (subset of shared FUTURES_MONTH_TO_INT)
MONTH_CODE_MAP = {code: FUTURES_MONTH_TO_INT[code] for code in QUARTERLY_MONTH_CODES}


@dataclass
class ExtractionResult:
    """Result of a data extraction run."""

    futures_rows: int = 0
    bond_rows: int = 0
    repo_rows: int = 0
    errors: list[str] | None = None
    futures: pd.DataFrame = field(
        default_factory=pd.DataFrame, repr=False, compare=False
    )
    basket: list[dict] = field(default_factory=list)
    bonds: dict[str, pd.DataFrame] = field(
        default_factory=dict, repr=False, compare=False
    )
    repo: dict[str, pd.DataFrame] = field(
        default_factory=dict, repr=False, compare=False
    )


class BondBasisExtractor:
    """
    Extracts bond basis prerequisite data from LSEG.

    Use as a context manager to close the default client after extraction.
    """

    def __init__(
        self,
        conn: psycopg.Connection[dict[str, Any]] | None = None,
        client: LSEGDataClient | None = None,
    ):
        self.conn = conn
        self._owns_client = client is None
        self.client = LSEGDataClient() if client is None else client

    def __enter__(self) -> BondBasisExtractor:
        return self

    def __exit__(self, *args: object) -> None:
        if self._owns_client:
            self.client.close()

    def _history(
        self,
        ric: str | list[str],
        fields: list[str],
        start: date,
        end: date,
        interval: str = "daily",
    ) -> pd.DataFrame:
        kwargs: dict[str, Any] = {
            "fields": fields,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "interval": interval,
        }
        if isinstance(ric, list) and len(ric) > 1:
            with suppress(TypeError, ValueError):
                if (
                    "raise_on_none"
                    in inspect.signature(self.client.get_history).parameters
                ):
                    kwargs["raise_on_none"] = True
        frame = self.client.get_history(ric, **kwargs)
        return frame if frame is not None else pd.DataFrame()

    def get_continuous_futures_history(
        self,
        root: str,
        start_date: date,
        end_date: date,
        granularity: str = "daily",
    ) -> pd.DataFrame:
        """
        Get historical prices for continuous front-month contract.

        Args:
            root: LSEG futures root (e.g., 'TY' for 10Y T-Note).
            start_date: Start date.
            end_date: End date.
            granularity: 'daily', 'hourly', etc.

        Returns:
            DataFrame with OHLCV data.
        """
        ric = f"{root}c1"
        logger.info(f"Fetching {ric} from {start_date} to {end_date}")

        return self._history(
            ric,
            ["OPEN_PRC", "HIGH_1", "LOW_1", "TRDPRC_1", "SETTLE", "ACVOL_1", "OPINT_1"],
            start_date,
            end_date,
            granularity,
        )

    def get_discrete_contract_history(
        self,
        root: str,
        month_code: str,
        year: int,
        start_date: date,
        end_date: date,
    ) -> pd.DataFrame:
        """
        Get historical prices for a specific futures contract.

        Archived contracts retain two year digits, e.g. TYZ25^2.
        """
        today = date.today()
        ric = f"{root}{month_code}{year % 100:02d}"
        if (year, MONTH_CODE_MAP[month_code]) < (today.year, today.month):
            ric += f"^{year // 10 % 10}"
        return self._history(
            ric,
            ["OPEN_PRC", "HIGH_1", "LOW_1", "SETTLE", "ACVOL_1", "OPINT_1"],
            start_date,
            end_date,
        )

    def get_current_deliverable_basket(
        self, root: str, *, errors: list[str] | None = None
    ) -> list[dict]:
        """
        Get current deliverable bonds for a futures contract.

        Note: Historical deliverable baskets are not available via API.
        This returns the CURRENT basket only.

        Args:
            root: LSEG futures root (e.g., 'TY').
            errors: Optional collector for invalid basket rows.

        Returns:
            List of bond info dicts with cusip, coupon, maturity, ric.
        """
        chain_ric = TREASURY_FUTURES.get(root, {}).get("deliverable_chain")
        if not chain_ric:
            logger.error(f"Unknown futures root: {root}")
            return []

        logger.info(f"Fetching deliverable basket from {chain_ric}")

        df = self.client.get_data(
            chain_ric,
            fields=[
                "DSPLY_NAME",
                "CF_CLOSE",
                "COUPN_DATE",
                "MATUR_DATE",
                "COUPN_RATE",
            ],
        )

        if df is None or len(df) == 0:
            logger.warning(f"No deliverable bonds found for {root}")
            return []

        bonds = []
        for position, row in enumerate(df.to_dict("records"), start=1):
            ric = row.get("Instrument")
            if not isinstance(ric, str) or not ric.strip():
                message = f"basket {root}: invalid Instrument in row {position}"
                logger.warning(message)
                if errors is not None:
                    errors.append(message)
                continue
            ric = ric.strip()
            # Extract CUSIP from RIC (e.g., '91282CFV8=' -> '91282CFV8')
            cusip = ric.replace("=", "") if "=" in ric else ric

            bonds.append(
                {
                    "ric": ric,
                    "cusip": cusip,
                    "name": row.get("DSPLY_NAME", ""),
                    "price": row.get("CF_CLOSE"),
                    "coupon_rate": row.get("COUPN_RATE"),
                    "maturity_date": row.get("MATUR_DATE"),
                }
            )

        logger.info(f"Found {len(bonds)} deliverable bonds for {root}")
        return bonds

    def get_bond_price_history(
        self,
        cusip_or_ric: str,
        start_date: date,
        end_date: date,
    ) -> pd.DataFrame:
        """
        Get historical prices for a bond via CUSIP or RIC.

        Args:
            cusip_or_ric: Bond CUSIP (e.g., '91282CFV8') or RIC ('91282CFV8=').
            start_date: Start date.
            end_date: End date.

        Returns:
            DataFrame with price history.
        """
        # Ensure RIC format
        ric = cusip_or_ric if "=" in cusip_or_ric else f"{cusip_or_ric}="

        logger.info(f"Fetching bond prices for {ric}")

        return self._history(
            ric,
            _BOND_FIELDS,
            start_date,
            end_date,
        )

    def get_repo_rate_history(
        self,
        start_date: date,
        end_date: date,
        tenor: str = "ON",
    ) -> pd.DataFrame:
        """
        Get historical repo rates.

        Args:
            start_date: Start date.
            end_date: End date.
            tenor: 'ON' (overnight), '1W', '1M', '2M', '3M'.

        Returns:
            DataFrame with repo rate history.
        """
        ric = _REPO_RICS.get(tenor)
        if not ric:
            logger.error(f"Unknown repo tenor: {tenor}")
            return pd.DataFrame()

        logger.info(f"Fetching repo rates for {tenor} ({ric})")

        return self._history(ric, _REPO_FIELDS, start_date, end_date)

    def extract_all(
        self,
        root: str,
        start_date: date,
        end_date: date,
    ) -> ExtractionResult:
        """
        Extract all bond basis prerequisites for a futures root.

        This extracts:
        1. Continuous futures prices
        2. Current deliverable basket bonds
        3. Bond price history for each deliverable
        4. Repo rates (ON and term)

        Args:
            root: LSEG futures root (e.g., 'TY').
            start_date: Start date (up to 5 years back).
            end_date: End date.

        Returns:
            Row counts, fetched datasets, and errors for each failed component.
        """
        errors: list[str] = []
        result = ExtractionResult(errors=errors)
        try:
            result.futures = self.get_continuous_futures_history(
                root, start_date, end_date
            )
            result.futures_rows = len(result.futures)
        except Exception as exc:
            errors.append(f"futures {root}: {exc}")

        try:
            if root not in TREASURY_FUTURES:
                raise ValueError(f"Unknown futures root: {root}")
            result.basket = self.get_current_deliverable_basket(root, errors=errors)
        except Exception as exc:
            errors.append(f"basket {root}: {exc}")

        bonds = {}
        for bond in result.basket:
            cusip = bond.get("cusip")
            if not cusip:
                errors.append("basket: missing CUSIP")
                continue
            bonds[cusip] = f"{cusip}="

        result.bonds = _fetch_raw_histories(
            bonds,
            lambda rics: self._history(rics, _BOND_FIELDS, start_date, end_date),
            on_error=lambda key, exc: errors.append(f"bond {key}: {exc}"),
        )
        result.repo = _fetch_raw_histories(
            {key: _REPO_RICS[key] for key in ("ON", "1M", "3M", "SOFR")},
            lambda rics: self._history(rics, _REPO_FIELDS, start_date, end_date),
            on_error=lambda key, exc: errors.append(f"repo {key}: {exc}"),
        )
        result.bond_rows = sum(map(len, result.bonds.values()))
        result.repo_rows = sum(map(len, result.repo.values()))

        logger.info(
            f"Extraction complete: {result.futures_rows} futures, "
            f"{result.bond_rows} bond, {result.repo_rows} repo rows"
        )

        return result


def get_first_delivery_date(month_code: str, year: int) -> date:
    """
    Get the first delivery date for a contract.

    Per CME specifications, bond eligibility is calculated from the first day
    of the delivery month (not the first business day).

    Args:
        month_code: Contract month code (H, M, U, Z).
        year: Full year (e.g., 2026).

    Returns:
        First day of the delivery month.
    """
    month = MONTH_CODE_MAP.get(month_code)
    if month is None:
        raise ValueError(f"Unknown month code: {month_code}")
    return date(year, month, 1)


def generate_contract_list(
    start_year: int,
    end_year: int,
) -> list[tuple[str, int, date]]:
    """
    Generate list of quarterly Treasury futures contracts for a date range.

    All Treasury futures use the same quarterly cycle (H, M, U, Z).

    Args:
        start_year: Start year (inclusive).
        end_year: End year (inclusive).

    Returns:
        List of (month_code, year, first_delivery_date) tuples.
    """
    contracts = []
    for year in range(start_year, end_year + 1):
        for month in CONTRACT_MONTHS:
            first_delivery = get_first_delivery_date(month, year)
            contracts.append((month, year, first_delivery))

    return contracts
