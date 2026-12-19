"""
Unit tests for the fetch module.

Tests symbol resolution, column normalization, and response parsing.
These tests use mocks and don't require LSEG Workspace.
"""

from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from lseg_toolkit.timeseries.constants import (
    BOND_COLUMN_MAPPING,
    QUOTE_COLUMN_MAPPING,
    RATE_COLUMN_MAPPING,
)
from lseg_toolkit.timeseries.enums import AssetClass, Granularity
from lseg_toolkit.timeseries.fetch import (
    GRANULARITY_TO_INTERVAL,
    _drop_sparse_intraday_ohlcv_rows,
    _normalize_columns,
    _split_multi_ric_response,
    fetch_govt_yields,
    fetch_timeseries,
    parse_govt_yield_symbol,
    resolve_ric,
)


class TestResolveRic:
    """Test symbol resolution to LSEG RICs."""

    def test_passthrough_ric_with_equals(self):
        """RICs ending with = should pass through unchanged."""
        assert resolve_ric("EUR=") == "EUR="
        assert resolve_ric("USD1MOIS=") == "USD1MOIS="
        assert resolve_ric("US10YT=RRPS") == "US10YT=RRPS"

    def test_passthrough_ric_with_continuous(self):
        """RICs containing c1/c2 should pass through unchanged."""
        assert resolve_ric("TYc1") == "TYc1"
        assert resolve_ric("FGBLc1") == "FGBLc1"
        assert resolve_ric("ESc2") == "ESc2"

    def test_futures_cme_to_lseg(self):
        """CME symbols should map to LSEG RICs."""
        assert resolve_ric("ZN") == "TYc1"
        assert resolve_ric("ZB") == "USc1"
        assert resolve_ric("ZF") == "FVc1"
        assert resolve_ric("ZT") == "TUc1"

    def test_futures_case_insensitive(self):
        """Futures resolution should be case-insensitive."""
        assert resolve_ric("zn") == "TYc1"
        assert resolve_ric("Zn") == "TYc1"
        assert resolve_ric("ZN") == "TYc1"

    def test_fx_pair_resolution(self):
        """FX pair symbols should map to RICs."""
        assert resolve_ric("EURUSD") == "EUR="
        assert resolve_ric("GBPUSD") == "GBP="
        assert resolve_ric("USDJPY") == "JPY="

    def test_fx_case_insensitive(self):
        """FX resolution should be case-insensitive."""
        assert resolve_ric("eurusd") == "EUR="
        assert resolve_ric("EurUsd") == "EUR="

    def test_ois_with_asset_class_hint(self):
        """OIS symbols should add = suffix when asset class specified."""
        assert resolve_ric("USD1MOIS", asset_class=AssetClass.OIS) == "USD1MOIS="
        assert resolve_ric("USD1YOIS", asset_class=AssetClass.OIS) == "USD1YOIS="

    def test_ois_auto_detect(self):
        """OIS symbols should be detected by OIS in name."""
        assert resolve_ric("USD1MOIS") == "USD1MOIS="
        assert resolve_ric("USD10YOIS") == "USD10YOIS="

    def test_stir_symbol_resolution(self):
        """Fed Funds continuous internal symbol should resolve to FFc1."""
        assert resolve_ric("FF_CONTINUOUS") == "FFc1"
        assert resolve_ric("ff_continuous") == "FFc1"
        assert resolve_ric("FF_CONTINUOUS_12") == "FFc12"
        assert resolve_ric("FFc12") == "FFc12"

    def test_parse_govt_yield_symbol_defaults_to_us(self):
        """Bare tenor should map to the US Treasury shorthand."""
        assert parse_govt_yield_symbol("10Y") == (
            "US",
            "10Y",
            "US10YT",
            "US10YT=RRPS",
        )

    def test_parse_govt_yield_symbol_explicit_country(self):
        """Explicit sovereign symbols should preserve their country code."""
        assert parse_govt_yield_symbol("DE10Y") == (
            "DE",
            "10Y",
            "DE10YT",
            "DE10YT=RR",
        )


class TestNormalizeColumns:
    """Test column name normalization from LSEG to storage schema."""

    def test_normalize_ohlcv_columns(self):
        """OHLCV columns should be normalized correctly."""
        df = pd.DataFrame(
            {
                "OPEN_PRC": [100.0],
                "HIGH_1": [101.0],
                "LOW_1": [99.0],
                "TRDPRC_1": [100.5],
                "ACVOL_UNS": [1000],
            }
        )

        result = _normalize_columns(df)

        assert "open" in result.columns
        assert "high" in result.columns
        assert "low" in result.columns
        assert "close" in result.columns
        assert "volume" in result.columns

    def test_normalize_fx_columns(self):
        """FX columns should be normalized correctly."""
        df = pd.DataFrame(
            {
                "BID": [1.0850],
                "ASK": [1.0852],
                "BID_HIGH_1": [1.0860],
                "BID_LOW_1": [1.0840],
            }
        )

        result = _normalize_columns(df, QUOTE_COLUMN_MAPPING)

        assert "bid" in result.columns
        assert "ask" in result.columns
        assert "bid_high" in result.columns
        assert "bid_low" in result.columns

    def test_normalize_rate_columns(self):
        """Rate columns should normalize to rate-specific names."""
        df = pd.DataFrame(
            {
                "BID": [4.10],
                "ASK": [4.12],
                "PRIMACT_1": [4.11],
                "BID_HIGH_1": [4.15],
                "BID_LOW_1": [4.05],
            }
        )

        result = _normalize_columns(df, RATE_COLUMN_MAPPING)

        assert "bid" in result.columns
        assert "ask" in result.columns
        assert "rate" in result.columns
        assert "high_rate" in result.columns
        assert "low_rate" in result.columns

    def test_normalize_bond_columns(self):
        """Bond/yield columns should normalize to bond-specific names."""
        df = pd.DataFrame(
            {
                "OPEN_PRC": [99.5],
                "MID_YLD_1": [4.25],
                "BID": [99.4],
                "ASK": [99.6],
            }
        )

        result = _normalize_columns(df, BOND_COLUMN_MAPPING)

        assert "open_price" in result.columns
        assert "yield" in result.columns
        assert "bid" in result.columns
        assert "ask" in result.columns

    def test_fetch_timeseries_derives_bond_yield_from_bid_ask_yields(self):
        """Bond fetch should backfill yield from bid/ask yield fields."""
        mock_client = MagicMock()
        mock_client.get_history.return_value = pd.DataFrame(
            {
                "BID": [99.4],
                "ASK": [99.6],
                "MID_YLD_1": [pd.NA],
                "B_YLD_1": [4.24],
                "A_YLD_1": [4.26],
                "OPEN_YLD": [4.20],
                "HIGH_YLD": [4.30],
                "LOW_YLD": [4.18],
            },
            index=pd.to_datetime(["2026-03-20"]),
        )

        result = fetch_timeseries(
            rics=["US10YT=RRPS"],
            start_date=date(2026, 3, 20),
            end_date=date(2026, 3, 21),
            granularity=Granularity.DAILY,
            client=mock_client,
            column_mapping=BOND_COLUMN_MAPPING,
        )

        assert "yield" in result.columns
        assert result.iloc[0]["yield"] == pytest.approx(4.25)
        assert result.iloc[0]["yield_bid"] == pytest.approx(4.24)
        assert result.iloc[0]["yield_ask"] == pytest.approx(4.26)
        assert result.iloc[0]["open_yield"] == pytest.approx(4.20)
        assert result.iloc[0]["yield_high"] == pytest.approx(4.30)
        assert result.iloc[0]["yield_low"] == pytest.approx(4.18)

    def test_normalize_preserves_unknown_columns(self):
        """Unknown columns should be preserved."""
        df = pd.DataFrame(
            {
                "CUSTOM_FIELD": [1.0],
                "ANOTHER_FIELD": [2.0],
            }
        )

        result = _normalize_columns(df)

        # Unknown columns are preserved (may be lowercased or not)
        assert len(result.columns) == 2

    def test_normalize_empty_dataframe(self):
        """Empty DataFrames should not raise errors."""
        df = pd.DataFrame()
        result = _normalize_columns(df)
        assert result.empty


class TestSparseIntradayFiltering:
    """Test early filtering of sparse intraday OHLCV rows."""

    def test_drop_sparse_intraday_ohlcv_rows(self):
        """Intraday OHLCV rows with null close should be dropped."""
        df = pd.DataFrame(
            {
                "open": [110.0, None],
                "high": [111.0, None],
                "low": [109.5, None],
                "close": [110.5, None],
                "volume": [1000, 250],
            },
            index=pd.to_datetime(["2026-03-20 14:00", "2026-03-20 15:00"]),
        )

        result = _drop_sparse_intraday_ohlcv_rows(
            df,
            granularity=Granularity.HOURLY,
        )

        assert len(result) == 1
        assert result.index[0] == pd.Timestamp("2026-03-20 14:00")

    def test_fetch_timeseries_drops_sparse_intraday_rows_after_normalization(self):
        """Sparse rows should be removed directly from the generic fetch path."""
        mock_client = MagicMock()
        mock_client.get_history.return_value = pd.DataFrame(
            {
                "OPEN_PRC": [110.0, None],
                "HIGH_1": [111.0, None],
                "LOW_1": [109.5, None],
                "TRDPRC_1": [110.5, None],
                "ACVOL_UNS": [1000, 250],
            },
            index=pd.to_datetime(["2026-03-20 14:00", "2026-03-20 15:00"]),
        )

        result = fetch_timeseries(
            rics=["TYc1"],
            start_date=date(2026, 3, 20),
            end_date=date(2026, 3, 21),
            granularity=Granularity.HOURLY,
            client=mock_client,
        )

        assert list(result.columns) == ["open", "high", "low", "close", "volume"]
        assert len(result) == 1
        assert result["close"].notna().all()


class TestGranularityMapping:
    """Test granularity to LSEG interval mapping."""

    def test_daily_mapping(self):
        """Daily granularity maps to 'daily'."""
        assert GRANULARITY_TO_INTERVAL[Granularity.DAILY] == "daily"

    def test_hourly_mapping(self):
        """Hourly granularity maps to 'hourly'."""
        assert GRANULARITY_TO_INTERVAL[Granularity.HOURLY] == "hourly"

    def test_minute_mappings(self):
        """Minute granularities map correctly."""
        assert GRANULARITY_TO_INTERVAL[Granularity.MINUTE_1] == "1min"
        assert GRANULARITY_TO_INTERVAL[Granularity.MINUTE_5] == "5min"
        assert GRANULARITY_TO_INTERVAL[Granularity.MINUTE_30] == "30min"

    def test_all_granularities_have_mapping(self):
        """All Granularity enum values should have mappings."""
        for granularity in Granularity:
            assert granularity in GRANULARITY_TO_INTERVAL


class TestFetchWithMocks:
    """Test fetch functions with mocked LSEG API calls."""

    @patch("lseg_toolkit.timeseries.fetch.fetch_timeseries")
    def test_fetch_futures_returns_dict(self, mock_fetch_timeseries):
        """fetch_futures should return dict of DataFrames."""
        from lseg_toolkit.timeseries.fetch import fetch_futures

        mock_fetch_timeseries.return_value = pd.DataFrame(
            {
                "open": [100.0, 101.0],
                "high": [101.0, 102.0],
                "low": [99.0, 100.0],
                "close": [100.5, 101.5],
                "volume": [1000, 1100],
            },
            index=pd.to_datetime(["2024-01-01", "2024-01-02"]),
        )

        result = fetch_futures(
            ["TYc1"],
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            granularity=Granularity.DAILY,
        )

        assert isinstance(result, dict)
        mock_fetch_timeseries.assert_called_once()

    @patch("lseg_toolkit.timeseries.fetch.fetch_timeseries")
    def test_fetch_fx_returns_dict(self, mock_fetch_timeseries):
        """fetch_fx should return dict of DataFrames."""
        from lseg_toolkit.timeseries.fetch import fetch_fx

        mock_fetch_timeseries.return_value = pd.DataFrame(
            {
                "bid": [1.0850],
                "ask": [1.0852],
            },
            index=pd.to_datetime(["2024-01-01"]),
        )

        result = fetch_fx(
            ["EURUSD"],
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        assert isinstance(result, dict)
        mock_fetch_timeseries.assert_called_once()


class TestSplitMultiRicResponse:
    """Test multi-RIC response splitting logic."""

    def test_split_single_ric_returns_dict(self):
        """Single RIC should return dict with one entry."""
        df = pd.DataFrame({"close": [100.0, 101.0]}, index=["2024-01-01", "2024-01-02"])
        key_to_ric = {"ZN": "TYc1"}

        result = _split_multi_ric_response(df, key_to_ric)

        assert len(result) == 1
        assert "ZN" in result
        assert len(result["ZN"]) == 2

    def test_split_with_instrument_column(self):
        """Multi-RIC with 'Instrument' column should split correctly."""
        df = pd.DataFrame(
            {
                "Instrument": ["TYc1", "TYc1", "USc1", "USc1"],
                "close": [100.0, 101.0, 150.0, 151.0],
                "date": ["2024-01-01", "2024-01-02", "2024-01-01", "2024-01-02"],
            }
        )
        key_to_ric = {"ZN": "TYc1", "ZB": "USc1"}

        result = _split_multi_ric_response(df, key_to_ric)

        assert len(result) == 2
        assert "ZN" in result
        assert "ZB" in result
        assert len(result["ZN"]) == 2
        assert len(result["ZB"]) == 2
        # Instrument column should be dropped
        assert "Instrument" not in result["ZN"].columns

    def test_split_with_multiindex(self):
        """Multi-RIC with MultiIndex should split correctly."""
        # Create MultiIndex DataFrame (date, ric)
        idx = pd.MultiIndex.from_tuples(
            [
                ("2024-01-01", "TYc1"),
                ("2024-01-02", "TYc1"),
                ("2024-01-01", "USc1"),
                ("2024-01-02", "USc1"),
            ],
            names=["date", "ric"],
        )
        df = pd.DataFrame({"close": [100.0, 101.0, 150.0, 151.0]}, index=idx)
        key_to_ric = {"ZN": "TYc1", "ZB": "USc1"}

        result = _split_multi_ric_response(df, key_to_ric)

        assert len(result) == 2
        assert "ZN" in result
        assert "ZB" in result

    def test_split_empty_dataframe(self):
        """Empty DataFrame should return empty dict."""
        df = pd.DataFrame()
        key_to_ric = {"ZN": "TYc1"}

        result = _split_multi_ric_response(df, key_to_ric)

        assert result == {}

    def test_split_missing_ric_in_response(self):
        """Missing RIC in response should not be included."""
        df = pd.DataFrame(
            {
                "Instrument": ["TYc1", "TYc1"],
                "close": [100.0, 101.0],
            }
        )
        key_to_ric = {"ZN": "TYc1", "ZB": "USc1"}  # USc1 not in response

        result = _split_multi_ric_response(df, key_to_ric)

        assert "ZN" in result
        assert "ZB" not in result


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_wide_futures_normalize_before_dropping_sparse_bars():
    from lseg_toolkit.timeseries.fetch import fetch_futures

    client = MagicMock()
    index = pd.date_range("2025-01-06", periods=3, freq="h", tz="UTC")
    client.get_history.return_value = pd.DataFrame(
        {
            ("TYc1", "TRDPRC_1"): [100, None, 102],
            ("TYc1", "ACVOL_UNS"): [1, 20, 3],
            ("USc1", "TRDPRC_1"): [None, 101, None],
            ("FVc1", "TRDPRC_1"): [None, None, None],
        },
        index=index,
    )
    result = fetch_futures(
        ["ZN", "ZB", "ZF"],
        date(2025, 1, 6),
        date(2025, 1, 7),
        Granularity.HOURLY,
        client=client,
    )
    assert list(result) == ["ZN", "ZB"]
    assert result["ZN"].index.equals(index[[0, 2]])
    assert result["ZB"].index.equals(index[[1]])
    assert result["ZN"]["volume"].tolist() == [1, 3]
    assert result["ZB"]["close"].tolist() == [101]


def test_wide_yields_derive_each_midpoint_independently():
    client = MagicMock()
    client.get_history.return_value = pd.DataFrame(
        {
            ("DE10YT=RR", "B_YLD_1"): [2, None],
            ("DE10YT=RR", "A_YLD_1"): [3, None],
            ("DE2YT=RR", "MID_YLD_1"): [None, 4],
        },
        index=pd.date_range("2025-01-06", periods=2),
    )
    result = fetch_govt_yields(
        ["DE10YT", "DE2YT"], date(2025, 1, 6), date(2025, 1, 7), client
    )
    assert result["DE10YT"]["yield"].tolist() == [2.5]
    assert result["DE2YT"]["yield"].tolist() == [4]
    client.get_history.assert_called_once()


def test_rate_precedence_and_fallback_are_per_row_with_duplicate_timestamps():
    df = pd.DataFrame(
        {
            "HST_CLOSE": [1, 2, 3],
            "MID_PRICE": [4, None, 6],
            "PRIMACT_1": [7, None, None],
        },
        index=[pd.Timestamp("2026-02-02")] * 3,
    )
    for source in (df, df.iloc[:, ::-1]):
        result = _normalize_columns(source, RATE_COLUMN_MAPPING)
        assert result.columns.tolist() == ["rate"]
        assert result.rate.tolist() == [7, 2, 6]
        assert result.index.equals(df.index)


@pytest.mark.parametrize("kind", ["flat", "indexed", "wide"])
def test_split_preserves_requested_order_and_omits_all_null_symbols(kind):
    days = pd.date_range("2025-02-01", periods=3, tz="UTC")[::-1]
    df = pd.DataFrame({"Instrument": ["A", "B", "A"], "close": [1, 2, 3]}, index=days)
    df = pd.concat([df, df.assign(Instrument="C", close=float("nan"))])
    if kind != "flat":
        df = df.set_index("Instrument", append=True)
    if kind == "wide":
        df = df.unstack().swaplevel(axis=1).reindex(days)
    result = _split_multi_ric_response(df, {"b": "B", "c": "C", "a": "A", "d": "D"})
    assert list(result) == ["b", "a"]
    assert result["a"].index.equals(days[[0, 2]])


@pytest.mark.parametrize(
    "name,args",
    [
        ("fetch_ois", ("USD", ["1M"])),
        ("fetch_fras", ("USD", ["1X4"])),
        ("fetch_govt_yields", (["DE10YT"],)),
        ("fetch_treasury_yields", (["10Y"],)),
    ],
)
def test_daily_only_rejects_before_sdk_call(name, args):
    from lseg_toolkit.timeseries import fetch

    client = MagicMock()
    with pytest.raises(ValueError, match="daily"):
        getattr(fetch, name)(
            *args,
            date(2025, 1, 1),
            date(2025, 1, 2),
            client=client,
            granularity=Granularity.HOURLY,
        )
    client.get_history.assert_not_called()


def test_bond_symbol_resolution():
    from lseg_toolkit.timeseries.fetch import get_bond_contract_chain

    assert resolve_ric("JGB") == "JGBc1"
    assert resolve_ric("DE10YT") == "DE10YT=RR"
    assert get_bond_contract_chain(
        "Z3Nc1", date(2025, 1, 1), date(2025, 1, 31), as_of=date(2025, 1, 1)
    ) == ["Z3NH25", "Z3NM25"]


@pytest.mark.parametrize("granularity", [Granularity.DAILY, Granularity.HOURLY])
def test_wide_missing_price_field_does_not_create_volume_only_instrument(granularity):
    from lseg_toolkit.timeseries.fetch import fetch_futures

    client = MagicMock()
    client.get_history.return_value = pd.DataFrame(
        {("TYc1", "ACVOL_UNS"): [10], ("USc1", "SETTLE"): [101]},
        index=pd.to_datetime(["2026-01-05"]),
    )
    result = fetch_futures(
        ["ZN", "ZB"], date(2026, 1, 5), date(2026, 1, 5), granularity, client=client
    )
    assert list(result) == ["ZB"]
    assert result["ZB"].settle.tolist() == [101]


def test_ois_falls_back_to_midpoint_after_primary_and_close():
    from lseg_toolkit.timeseries.fetch import fetch_ois

    client = MagicMock()
    client.get_history.return_value = pd.DataFrame(
        {
            "HST_CLOSE": pd.array([1, 2, None], dtype="Int64"),
            "PRIMACT_1": pd.array([3, None, None], dtype="Int64"),
            "BID": [1, 1, 1],
            "ASK": [2, 2, 2],
        },
        index=pd.date_range("2026-01-05", periods=3),
    )
    result = fetch_ois("USD", ["1M"], date(2026, 1, 5), date(2026, 1, 7), client=client)
    assert result["1M"].rate.tolist() == [3, 2, 1.5]


def test_mixed_government_yields_batch_preserves_order_and_us_midpoint():
    client = MagicMock()
    client.get_history.return_value = pd.DataFrame(
        {
            ("US10YT=RRPS", "B_YLD_1"): [4.0],
            ("US10YT=RRPS", "A_YLD_1"): [4.5],
            ("DE2YT=RR", "MID_YLD_1"): [2.1],
        },
        index=pd.to_datetime(["2025-01-06"]),
    )
    day = date(2025, 1, 6)
    result = fetch_govt_yields(["DE2Y", "10Y", "US10YT"], day, day, client)
    client.get_history.assert_called_once()
    request = client.get_history.call_args.kwargs
    assert request["rics"] == ["DE2YT=RR", "US10YT=RRPS"]
    assert request["fields"] is None
    assert list(result) == ["DE2YT", "US10YT"]
    assert result["US10YT"]["yield"].tolist() == [4.25]
    assert result["DE2YT"]["yield"].tolist() == [2.1]


def test_rejected_yield_batch_isolates_failures_with_provider_defaults():
    from lseg_toolkit.exceptions import DataRetrievalError

    client = MagicMock()
    client.get_history.side_effect = [
        DataRetrievalError("unsupported field"),
        DataRetrievalError("unavailable treasury"),
        pd.DataFrame({"MID_YLD_1": [2.5]}, index=pd.to_datetime(["2025-01-06"])),
    ]

    day = date(2025, 1, 6)
    result = fetch_govt_yields(["10Y", "DE2Y"], day, day, client)
    assert list(result) == ["DE2YT"]
    _, treasury, bund = client.get_history.call_args_list
    assert treasury.kwargs["fields"] is None
    assert bund.kwargs["fields"] is None


def test_ordered_sovereign_curves_match_validated_history_rics():
    from lseg_toolkit.timeseries.constants import SOVEREIGN_YIELD_RICS

    expected = {
        "US": "1M 2M 3M 4M 6M 1Y 2Y 3Y 5Y 7Y 10Y 20Y 30Y",
        "DE": "1M 3M 6M 9M 1Y 2Y 3Y 4Y 5Y 6Y 7Y 8Y 9Y 10Y 15Y 20Y 25Y 30Y",
        "GB": "1M 3M 6M 1Y 2Y 3Y 4Y 5Y 6Y 7Y 8Y 9Y 10Y 12Y 15Y 20Y 25Y 30Y 40Y 50Y",
        "FR": "1M 3M 6M 9M 1Y 2Y 3Y 4Y 5Y 6Y 7Y 8Y 9Y 10Y 15Y 20Y 25Y 30Y 50Y",
        "IT": "1M 3M 6M 9M 1Y 2Y 3Y 4Y 5Y 6Y 7Y 8Y 9Y 10Y 15Y 20Y 25Y 30Y 50Y",
        "CA": "1M 2M 3M 6M 1Y 2Y 3Y 4Y 5Y 7Y 10Y 20Y 30Y",
        "JP": "",
        "ES": "1M 3M 6M 9M 1Y 2Y 3Y 4Y 5Y 6Y 7Y 8Y 9Y 10Y 15Y 20Y 25Y 30Y",
        "NL": "1M 3M 6M 2Y 3Y 4Y 5Y 6Y 7Y 8Y 9Y 10Y 15Y 20Y 25Y 30Y",
        "BE": "3M 6M 9M 1Y 2Y 3Y 4Y 5Y 6Y 7Y 8Y 9Y 10Y 15Y 20Y 30Y 50Y",
        "AT": "3M 6M 1Y 2Y 3Y 4Y 5Y 6Y 7Y 8Y 9Y 10Y 15Y 20Y 25Y 30Y 40Y 50Y",
        "CH": "1M 2M 3M 6M 1Y 2Y 3Y 4Y 5Y 6Y 7Y 8Y 9Y 10Y 15Y 20Y 30Y 40Y",
        "AU": "1Y 2Y 3Y 4Y 5Y 6Y 7Y 8Y 9Y 10Y 12Y 15Y 20Y 30Y",
    }
    assert list(SOVEREIGN_YIELD_RICS) == list(expected)
    for country, tenors in expected.items():
        suffix = "RRPS" if country == "US" else "RR"
        assert list(SOVEREIGN_YIELD_RICS[country].items()) == [
            (tenor, f"{country}{tenor}T={suffix}") for tenor in tenors.split()
        ]


def test_ordered_rate_tenors_match_validated_curves():
    from lseg_toolkit.timeseries import constants

    expected = {
        "USD_OIS_TENORS": (
            "1M 2M 3M 4M 5M 6M 9M 1Y 18M 2Y 3Y 4Y "
            "5Y 6Y 7Y 8Y 9Y 10Y 12Y 15Y 20Y 25Y 30Y"
        ),
        "EUR_OIS_TENORS": "1M 2M 3M 6M 9M 1Y 18M 2Y",
        "USD_FRA_TENORS": "1X4 2X5 3X6 4X7 5X8 6X9 1X7 2X8 3X9",
        "USD_DEPOSIT_TENORS": "ON TN SW 1M 3M 6M 9M 1Y",
        "EUR_IRS_TENORS": (
            "1Y 2Y 3Y 4Y 5Y 6Y 7Y 8Y 9Y 10Y 12Y 15Y 20Y 25Y 30Y 40Y 50Y"
        ),
        "EUR_FRA_TENORS": "1X4 2X5 3X6 4X7 5X8 6X9 6X12 9X12",
        "GBP_OIS_TENORS": "1M 2M 3M 6M 9M 1Y 2Y 3Y 5Y 7Y 10Y 15Y 20Y 30Y",
        "GBP_FRA_TENORS": "1X4 2X5 3X6 4X7 5X8 6X9 6X12 9X12",
        "G7_OIS_TENORS": "1M 3M 6M 1Y 2Y 5Y 10Y 30Y",
        "G7_IRS_TENORS": "1Y 2Y 3Y 5Y 7Y 10Y 15Y 20Y 30Y",
        "GBP_IRS_TENORS": (
            "1Y 2Y 3Y 4Y 5Y 6Y 7Y 8Y 9Y 10Y 12Y 15Y 20Y 25Y 30Y 40Y 50Y"
        ),
        "USD_IRS_TENORS": "1Y 2Y 3Y 4Y 5Y 7Y 10Y 15Y 20Y 30Y",
        "FRA_TENORS": "1X4 3X6 6X9 6X12",
    }
    for name, tenors in expected.items():
        assert getattr(constants, name) == tenors.split(), name
    assert list(constants.USD_REPO_RICS.items()) == [
        (tenor, f"US{tenor}RP=")
        for tenor in ("ON", "1W", "2W", "3W", "1M", "2M", "3M", "6M")
    ]

    assert list(constants.EURIBOR_RICS.items()) == [
        ("1M", "EURIBOR1MD="),
        ("3M", "EURIBOR3MD="),
        ("6M", "EURIBOR6MD="),
        ("12M", "EURIBOR1YD="),
    ]


def test_fetch_govt_yields_retries_individually_when_batch_returns_none(monkeypatch):
    from lseg_toolkit.timeseries.client import LSEGDataClient

    calls: list[list[str]] = []

    def fake_sdk(universe, fields, start, end, interval):
        calls.append(list(universe))
        if len(universe) > 1:
            return None
        return pd.DataFrame({"B_YLD_1": [4.25]}, index=pd.to_datetime(["2025-01-02"]))

    client = LSEGDataClient()
    monkeypatch.setattr(client, "_ensure_session", lambda: None)
    monkeypatch.setattr(client, "_rate_limit", lambda: None)
    monkeypatch.setattr("lseg_toolkit.timeseries.client.rd.get_history", fake_sdk)
    client.config.max_retries = 1

    results = fetch_govt_yields(
        ["10Y", "DE10Y"], date(2025, 1, 2), date(2025, 1, 2), client=client
    )

    assert set(results) == {"US10YT", "DE10YT"}
    assert calls[0] == ["US10YT=RRPS", "DE10YT=RR"]
    assert calls[1:] == [["US10YT=RRPS"], ["DE10YT=RR"]]


def test_fetch_raw_histories_retries_individually_on_empty_batch():
    from lseg_toolkit.timeseries.fetch import _fetch_raw_histories

    calls: list[str | list[str]] = []

    def fake_fetch(rics: str | list[str]) -> pd.DataFrame:
        calls.append(rics)
        if isinstance(rics, list):
            return pd.DataFrame()
        return pd.DataFrame({"TRDPRC_1": [95.0]}, index=pd.to_datetime(["2025-01-02"]))

    results = _fetch_raw_histories({"A": "Ac1", "B": "Bc1"}, fake_fetch)

    assert set(results) == {"A", "B"}
    assert all(len(frame) == 1 for frame in results.values())
    assert calls == [["Ac1", "Bc1"], "Ac1", "Bc1"]


@pytest.mark.parametrize("interval", list(Granularity))
def test_single_history_requests_entire_utc_day_and_excludes_neighbors(
    monkeypatch, interval
):
    from lseg_toolkit.timeseries.cache import fetch_single_history
    from lseg_toolkit.timeseries.client import LSEGDataClient

    day = date(2025, 12, 1)
    client = LSEGDataClient()
    monkeypatch.setattr(client, "_ensure_session", lambda: None)
    monkeypatch.setattr(client, "_rate_limit", lambda: None)
    calendar = interval in (Granularity.DAILY, Granularity.WEEKLY, Granularity.MONTHLY)
    index = (
        pd.date_range("2025-11-30", periods=3)
        if calendar
        else pd.date_range("2025-11-30 23:00", periods=26, freq="h")
    )
    sdk = MagicMock(return_value=pd.DataFrame({"BID": 1.0}, index=index))
    monkeypatch.setattr("lseg_toolkit.timeseries.client.rd.get_history", sdk)
    result = fetch_single_history(client, "EUR=", day, day, interval)
    sdk.assert_called_once_with(
        universe=["EUR="],
        fields=None,
        interval=interval.value,
        start="2025-11-30" if calendar else "2025-12-01T00:00:00Z",
        end="2025-12-01" if calendar else "2025-12-01T23:59:59Z",
    )
    assert result.index.equals(index[1:-1].tz_localize("UTC"))


def test_fx_batch_sdk_type_error_keeps_valid_instrument():
    from lseg_toolkit.timeseries.fetch import fetch_fx

    client = MagicMock()
    day = date(2025, 12, 1)
    client.get_history.side_effect = [
        TypeError("'UniverseContainer' object is not subscriptable"),
        pd.DataFrame({"BID": [1.0, 1.1]}, index=pd.date_range("2025-11-30", periods=2)),
        TypeError("unsupported RIC"),
    ]
    result = fetch_fx(["EURUSD", "GBPUSD"], day, day, client=client)
    assert list(result) == ["EURUSD"]
    assert result["EURUSD"].bid.tolist() == [1.1]
    assert all(
        call.kwargs["fields"] is None for call in client.get_history.call_args_list
    )
