"""
Data processing utilities for LSEG financial data.

Common transformations and calculations used across projects.
"""

import pandas as pd

from .exceptions import ConfigurationError


class DataProcessor:
    """
    Utility class for processing and transforming financial data.

    Provides methods for:
    - Data cleaning and validation
    - Common calculations (growth rates, averages)
    - Timezone conversions
    """

    @staticmethod
    def calculate_yoy_growth(current: pd.Series, prior: pd.Series) -> pd.Series:
        """
        Calculate year-over-year growth rates.

        Args:
            current: Current period values
            prior: Prior period values

        Returns:
            Series with YoY growth percentages
        """
        return ((current - prior) / prior.mask(prior.eq(0)) * 100).round(2)

    calculate_growth = calculate_yoy_growth

    @staticmethod
    def format_market_cap(values: pd.Series) -> pd.Series:
        """
        Convert market cap values to millions with 2 decimal places.

        Args:
            values: Market cap values

        Returns:
            Series with values in millions, rounded to 2 decimals
        """
        return (values / 1_000_000).round(2)

    @staticmethod
    def convert_timezone(
        timestamps: pd.Series, target_tz: str = "US/Eastern"
    ) -> pd.Series:
        """
        Convert timestamps to target timezone.

        Args:
            timestamps: Series of datetime values
            target_tz: Target timezone string (e.g., 'US/Eastern', 'Europe/London')

        Returns:
            Series with converted timestamps

        Raises:
            ValueError: If an input timestamp cannot be parsed
            ConfigurationError: If target_tz is not a valid timezone
        """
        try:
            utc = pd.to_datetime(timestamps, utc=True, format="mixed")
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid timestamp: {exc}") from exc
        try:
            return utc.dt.tz_convert(target_tz)
        except (KeyError, TypeError, ValueError) as e:
            raise ConfigurationError(f"Invalid timezone '{target_tz}': {e}") from e
