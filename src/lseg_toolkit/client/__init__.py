"""
LSEG API Client - Modular wrapper for accessing LSEG/Refinitiv data.
"""

from .company import get_company_data
from .consensus import get_consensus_estimates, get_consensus_estimates_multi
from .constituents import (
    AVAILABLE_INDICES,
    get_available_indices,
    get_index_constituents,
)
from .earnings import get_earnings_data, get_since_last_earnings_return
from .financial import get_financial_ratios
from .session import SessionManager


class LsegEquityClient(SessionManager):
    """
    Client for accessing LSEG/Refinitiv equity and fundamental data.

    Provides methods for:
    - Session management (inherited from SessionManager)
    - Fetching company data by index constituents
    - Retrieving market data (prices, market caps)
    - Getting earnings data and estimates
    - Accessing financial ratios and analyst targets
    """

    get_available_indices = staticmethod(get_available_indices)
    get_index_constituents = staticmethod(get_index_constituents)
    get_company_data = staticmethod(get_company_data)
    get_earnings_data = staticmethod(get_earnings_data)
    get_financial_ratios = staticmethod(get_financial_ratios)
    get_since_last_earnings_return = staticmethod(get_since_last_earnings_return)
    get_consensus_estimates = staticmethod(get_consensus_estimates)
    get_consensus_estimates_multi = staticmethod(get_consensus_estimates_multi)


# Re-export for convenience
__all__ = [
    "LsegEquityClient",
    "SessionManager",
    "get_available_indices",
    "get_index_constituents",
    "get_company_data",
    "AVAILABLE_INDICES",
]
