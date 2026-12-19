"""Tests for data processing utilities."""

import pandas as pd

from lseg_toolkit.data import DataProcessor


class TestDataProcessor:
    """Test cases for DataProcessor."""

    def test_calculate_yoy_growth(self):
        """Test YoY growth calculation."""
        current = pd.Series([110, 120, 100])
        prior = pd.Series([100, 100, 100])
        expected = pd.Series([10.0, 20.0, 0.0])

        result = DataProcessor.calculate_yoy_growth(current, prior)
        pd.testing.assert_series_equal(result, expected)

    def test_format_market_cap(self):
        """Test market cap formatting to millions."""
        values = pd.Series([1_000_000_000, 500_000_000, 2_500_000_000])
        expected = pd.Series([1000.0, 500.0, 2500.0])

        result = DataProcessor.format_market_cap(values)
        pd.testing.assert_series_equal(result, expected)

    def test_zero_prior_growth_is_missing(self):
        growth = DataProcessor.calculate_growth(
            pd.Series([1, -1, 0, 1]), pd.Series([0, 0, 0, 2])
        )
        assert growth.iloc[:3].isna().all()
        assert growth.iloc[3] == -50

    def test_naive_and_aware_timezone(self):
        times = pd.Series(["2025-10-30T20:00:00Z", "2025-10-30 20:00:00"])
        converted = DataProcessor.convert_timezone(times)
        assert converted.dt.hour.tolist() == [16, 16]

    def test_invalid_timezone_and_timestamp_are_distinct(self):
        import pytest

        from lseg_toolkit.exceptions import ConfigurationError

        with pytest.raises(ConfigurationError, match="Invalid timezone"):
            DataProcessor.convert_timezone(pd.Series(["2025-01-01"]), "Bad/Zone")
        with pytest.raises(ValueError, match="Invalid timestamp"):
            DataProcessor.convert_timezone(pd.Series(["bad"]))
