"""
STIR futures contract generation and discovery.

Generates RIC patterns for historical STIR futures contracts.
Fed Funds (FF) is monthly. SOFR, Euribor, SONIA are quarterly (H, M, U, Z).
"""

from datetime import date
from typing import Literal

from lseg_toolkit.timeseries._contracts import (
    delivery_month,
    delivery_ric,
    month_code,
    validate_ff_rank,
)
from lseg_toolkit.timeseries.constants import STIR_FUTURES_RICS

# Product type for type hints
StirProduct = Literal["FF", "SRA", "FEI", "SON"]

# Contract specifications (extends constants.py with metadata)
STIR_CONTRACT_SPECS: dict[str, dict] = {
    "FF": {
        "name": "30-Day Fed Funds",
        "exchange": "CME",
        "cme_symbol": "ZQ",
        "months": "monthly",
        "first_year": 1988,
    },
    "SRA": {
        "name": "3-Month SOFR",
        "exchange": "CME",
        "cme_symbol": "SR3",
        "months": "quarterly",
        "first_year": 2018,
    },
    "FEI": {
        "name": "3-Month Euribor",
        "exchange": "EUREX",
        "cme_symbol": None,
        "months": "quarterly",
        "first_year": 1999,
    },
    "SON": {
        "name": "3-Month SONIA",
        "exchange": "ICE",
        "cme_symbol": None,
        "months": "quarterly",
        "first_year": 2018,
    },
}


def generate_contract_rics(
    product: StirProduct,
    start_year: int,
    end_year: int,
) -> list[str]:
    """
    Generate LSEG RICs for historical contracts.

    Args:
        product: One of FF, SRA, FEI, SON
        start_year: First year (e.g., 2020)
        end_year: Last year (e.g., 2025)

    Returns:
        List of RICs like ['FFZ20', 'FFF21', 'FFG21', ...]

    Example:
        >>> generate_contract_rics("FF", 2023, 2024)
        ['FFF23', 'FFG23', ..., 'FFZ23', 'FFF24', ..., 'FFZ24']
    """
    spec = STIR_CONTRACT_SPECS.get(product)
    if not spec:
        raise ValueError(
            f"Unknown product: {product}. Use one of {list(STIR_CONTRACT_SPECS.keys())}"
        )

    step = 3 if spec["months"] == "quarterly" else 1
    return [
        delivery_ric(product, year, month)
        for year in range(start_year, end_year + 1)
        for month in range(step, 13, step)
    ]


def get_contract_expiry_month(ric: str) -> tuple[int, int] | None:
    """
    Extract year and month from a contract RIC.

    Args:
        ric: Contract RIC like 'FFZ24' or 'SRAH25'

    Returns:
        (year, month) tuple or None if unparseable

    Example:
        >>> get_contract_expiry_month("FFZ24")
        (2024, 12)
        >>> get_contract_expiry_month("SRAH25")
        (2025, 3)
    """
    return delivery_month(ric)


def get_active_contracts(
    product: StirProduct,
    as_of: date | None = None,
    num_contracts: int = 12,
) -> list[str]:
    """
    Get the N front-month contracts as of a given date.

    Args:
        product: Product code
        as_of: Reference date (default: today)
        num_contracts: Number of contracts to return

    Returns:
        List of RICs for front N contracts
    """
    if as_of is None:
        as_of = date.today()

    return [
        _rank_delivery(product, as_of, rank) for rank in range(1, num_contracts + 1)
    ]


def get_chain_ric(product: StirProduct) -> str:
    """Get the chain RIC for discovering all contracts."""
    # Use existing constants where available
    chain_key = {
        "FF": "FF_CHAIN",
        "SRA": "SOFR_3M_CHAIN",
        "FEI": "EURIBOR_CHAIN",
    }.get(product)

    if chain_key and chain_key in STIR_FUTURES_RICS:
        return STIR_FUTURES_RICS[chain_key]

    return f"0#{product}:"


def get_continuous_ric(product: StirProduct, month: int = 1) -> str:
    """Get continuous contract RIC (e.g., FFc1, SRAc2)."""
    if product == "FF":
        validate_ff_rank(month)
    return f"{product}c{month}"


def get_futures_month_code(dt: date) -> tuple[str, str]:
    """
    Get the futures month code and year suffix for a date.

    Args:
        dt: The date

    Returns:
        Tuple of (month_code, year_suffix)

    Example:
        >>> get_futures_month_code(date(2024, 12, 15))
        ('Z', '24')
        >>> get_futures_month_code(date(2025, 1, 10))
        ('F', '25')
    """
    return month_code(dt.year, dt.month)


def get_front_month_contract(
    product: StirProduct,
    as_of: date,
) -> str:
    """
    Get the front-month contract RIC for a given date.

    For Fed Funds (FF), the front month during a given month is the contract
    for that same calendar month. For example, during December 2025 the
    front contract remains ``FFZ25`` through month-end, then rolls to
    ``FFF26`` on the first trading day of January 2026.

    For quarterly products (SRA, FEI, SON), the front month is the next
    quarterly expiry (Mar, Jun, Sep, Dec).

    Args:
        product: Product code (FF, SRA, FEI, SON)
        as_of: The date to check

    Returns:
        Contract RIC (e.g., 'FFX24' for November 2024)

    Example:
        >>> get_front_month_contract("FF", date(2024, 10, 15))
        'FFV24'  # October contract is front during October
        >>> get_front_month_contract("FF", date(2024, 12, 15))
        'FFZ24'  # December 2024 contract is front during December
    """
    return get_continuous_rank_contract(product, as_of)


def get_continuous_rank_contract(
    product: StirProduct,
    as_of: date,
    rank: int = 1,
) -> str:
    """
    Get the discrete contract corresponding to a continuous rank on a date.

    For example, if FFc1 is ``FFV25`` on 2025-10-15, then FFc2 is ``FFX25``,
    FFc3 is ``FFZ25``, etc.

    Args:
        product: Product code (FF, SRA, FEI, SON)
        as_of: The date to check
        rank: Continuous rank (1-based)

    Returns:
        Contract RIC for the requested continuous rank on that date.
    """
    if product == "FF":
        validate_ff_rank(rank)
    elif rank < 1:
        raise ValueError(f"rank must be >= 1, got {rank}")
    return _rank_delivery(product, as_of, rank)


def _rank_delivery(product: StirProduct, as_of: date, rank: int) -> str:
    step = 3 if STIR_CONTRACT_SPECS[product]["months"] == "quarterly" else 1
    # Round up to the end of this delivery period, then advance rank - 1.
    month_index = ((as_of.month - 1) // step + rank) * step - 1
    years, month = divmod(month_index, 12)
    return delivery_ric(product, as_of.year + years, month + 1)
