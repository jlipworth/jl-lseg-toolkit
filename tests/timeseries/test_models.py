"""Tests for timeseries models and config."""

from datetime import date, datetime, timedelta

import pytest

from lseg_toolkit.timeseries import (
    AssetClass,
    ContinuousType,
    FuturesMonth,
    Granularity,
    RollEvent,
    RollMethod,
    TimeSeriesConfig,
)
from lseg_toolkit.timeseries._contracts import futures_root


class TestTimeSeriesConfig:
    """Tests for TimeSeriesConfig."""

    def test_default_config(self):
        """Test default configuration."""
        config = TimeSeriesConfig()
        today = date.today()
        assert abs((config.start_date - (today - timedelta(days=365))).days) <= 7
        assert abs((config.end_date - today).days) <= 1
        assert config.symbols == []
        assert config.asset_class is None
        assert config.granularity == Granularity.DAILY
        assert config.continuous is False
        assert config.continuous_type == ContinuousType.RATIO_ADJUSTED
        assert config.roll_method == RollMethod.VOLUME_SWITCH

    def test_custom_config(self):
        """Test custom configuration."""
        start = date(2024, 1, 1)
        end = date(2024, 12, 31)
        config = TimeSeriesConfig(
            symbols=["ZN", "ZB"],
            asset_class=AssetClass.BOND_FUTURES,
            start_date=start,
            end_date=end,
            granularity=Granularity.DAILY,  # Use daily for full year
            continuous=True,
        )
        assert config.symbols == ["ZN", "ZB"]
        assert config.asset_class == AssetClass.BOND_FUTURES
        assert config.start_date == start
        assert config.end_date == end
        assert config.granularity == Granularity.DAILY
        assert config.continuous is True

    def test_date_validation(self):
        """Test date range validation."""
        with pytest.raises(ValueError, match="start_date must be <= end_date"):
            TimeSeriesConfig(
                symbols=["ZN"],
                start_date=date(2024, 12, 31),
                end_date=date(2024, 1, 1),
            )

    def test_intraday_date_range_validation(self):
        """Test intraday data date range limit (365 days max)."""
        with pytest.raises(
            ValueError, match="Intraday data only available for ~365 days"
        ):
            TimeSeriesConfig(
                symbols=["ZN"],
                start_date=date(2023, 1, 1),
                end_date=date(2024, 12, 31),  # > 365 days
                granularity=Granularity.MINUTE_5,
            )

    def test_datetime_conversion(self):
        """Test datetime to date conversion."""
        config = TimeSeriesConfig(
            symbols=["ZN"],
            start_date=datetime(2024, 1, 1, 12, 0, 0),
            end_date=datetime(2024, 1, 31, 18, 0, 0),
        )
        assert config.start_date == date(2024, 1, 1)
        assert config.end_date == date(2024, 1, 31)

    def test_to_dict(self):
        """Test config serialization."""
        config = TimeSeriesConfig(
            symbols=["ZN"],
            asset_class=AssetClass.BOND_FUTURES,
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
        )
        d = config.to_dict()
        assert d["symbols"] == ["ZN"]
        assert d["asset_class"] == "bond_futures"
        assert d["start_date"] == "2024-01-01"
        assert d["end_date"] == "2024-12-31"


@pytest.mark.parametrize(
    "member, value",
    [
        (AssetClass.BOND_FUTURES, "bond_futures"),
        (AssetClass.FX_SPOT, "fx_spot"),
        (AssetClass.OIS, "ois"),
        (Granularity.DAILY, "daily"),
        (Granularity.HOURLY, "hourly"),
        (Granularity.MINUTE_1, "1min"),
        (ContinuousType.DISCRETE, "discrete"),
        (ContinuousType.UNADJUSTED, "unadjusted"),
        (ContinuousType.RATIO_ADJUSTED, "ratio_adjusted"),
        (RollMethod.VOLUME_SWITCH, "volume_switch"),
        (RollMethod.FIRST_NOTICE, "first_notice"),
        (RollMethod.FIXED_DAYS, "fixed_days"),
        (FuturesMonth.H, "H"),
        (FuturesMonth.M, "M"),
        (FuturesMonth.U, "U"),
        (FuturesMonth.Z, "Z"),
    ],
)
def test_enum_serialization(member, value):
    assert member.value == value


class TestRollEvent:
    """Tests for RollEvent dataclass."""

    def test_roll_event(self):
        """Test RollEvent dataclass."""
        event = RollEvent(
            roll_date=date(2024, 3, 15),
            from_contract="TYH24",
            to_contract="TYM24",
            from_price=110.0,
            to_price=110.5,
            roll_method="volume_switch",
        )
        assert event.price_gap == 0.5
        assert event.adjustment_factor == pytest.approx(110.5 / 110.0, rel=1e-6)

    def test_roll_event_to_dict(self):
        """Test RollEvent serialization."""
        event = RollEvent(
            roll_date=date(2024, 3, 15),
            from_contract="TYH24",
            to_contract="TYM24",
            from_price=110.0,
            to_price=110.5,
        )
        d = event.to_dict()
        assert d["roll_date"] == "2024-03-15"
        assert d["from_contract"] == "TYH24"
        assert d["to_contract"] == "TYM24"


@pytest.mark.parametrize(
    "symbol,expected",
    [
        ("TUH26", "TU"),
        ("YMM26", "YM"),
        ("FFG26", "FF"),
        ("TYZ5^2", "TY"),
        ("Z3Nc12", "Z3N"),
        ("FFc1", "FF"),
        ("FFc13", "FF"),
        ("FFc99", "FF"),
        ("FFc100", "FFc100"),
        ("YM", "YM"),
        ("Z3N", "Z3N"),
        *((f"YM{month}6", "YM") for month in "FGHJKMNQUVXZ"),
    ],
)
def test_futures_root_suffixes(symbol, expected):
    assert futures_root(symbol) == expected


@pytest.mark.parametrize("month", [-1, 0, 13])
def test_invalid_month(month):
    with pytest.raises(ValueError):
        FuturesMonth.from_month(month)
