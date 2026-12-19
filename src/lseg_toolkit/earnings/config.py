"""
Configuration for earnings report generation.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import pytz

from ..client.config import validate_market_caps
from ..exceptions import ConfigurationError


def _default_start_date() -> datetime:
    """Get default start date (Monday of current week)."""
    today = datetime.now()
    return today - timedelta(days=today.weekday())


def _default_end_date() -> datetime:
    """Get default end date (Sunday of current week)."""
    today = datetime.now()
    start = today - timedelta(days=today.weekday())
    return start + timedelta(days=6)


@dataclass
class EarningsConfig:
    """
    Configuration for earnings report generation.

    Attributes:
        index: Index symbol (SPX, NDX, R2K, DAX, ESTX50, etc.)
        min_market_cap: Minimum market cap filter in millions (None = no limit)
        max_market_cap: Maximum market cap filter in millions (None = no limit)
        start_date: Start date for earnings releases (defaults to Monday of current week)
        end_date: End date for earnings releases (defaults to Sunday of current week)
        timezone: Timezone for earnings times (default: US/Eastern)
        output_dir: Directory for exported reports
        consensus_date: Date for consensus estimate snapshot (set automatically in __post_init__)
    """

    index: str = "SPX"
    min_market_cap: float | None = None
    max_market_cap: float | None = None
    start_date: datetime = field(default_factory=_default_start_date)
    end_date: datetime = field(default_factory=_default_end_date)
    timezone: str = "US/Eastern"
    output_dir: str = "exports"
    consensus_date: datetime = field(init=False)

    def __post_init__(self):
        """Calculate consensus snapshot date."""
        validate_market_caps(self.min_market_cap, self.max_market_cap)
        if self.timezone not in pytz.all_timezones_set:
            raise ConfigurationError(f"Invalid timezone: {self.timezone}")
        start = (
            self.start_date.date()
            if isinstance(self.start_date, datetime)
            else self.start_date
        )
        end = (
            self.end_date.date()
            if isinstance(self.end_date, datetime)
            else self.end_date
        )
        if start > end:
            raise ConfigurationError("start_date must be on or before end_date")
        # Freeze estimates before the first report, capped at today.
        snapshot = min(start - timedelta(days=1), datetime.now().date())
        self.consensus_date = datetime.combine(snapshot, datetime.min.time())

    def to_dict(self):
        """Convert config to dictionary for summary sheet."""
        return {
            "Index": self.index,
            "Min Market Cap (M)": self.min_market_cap or "None",
            "Max Market Cap (M)": self.max_market_cap or "None",
            "Start Date": self.start_date.strftime("%Y-%m-%d"),
            "End Date": self.end_date.strftime("%Y-%m-%d"),
            "Consensus Estimates As Of": self.consensus_date.strftime("%Y-%m-%d"),
            "Timezone": self.timezone,
        }
