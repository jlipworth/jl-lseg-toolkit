"""Tests for timezone conversion utilities."""

from datetime import datetime

import pandas as pd
import pytest

from lseg_toolkit.timezone_utils import (
    add_timezone_converted_columns,
    convert_datetime_to_timezone,
    convert_earnings_times,
)


@pytest.mark.parametrize(
    ("gmt", "timezone", "expected"),
    [
        (datetime(2025, 10, 30, 20), "US/Eastern", "16:00 EDT"),
        (datetime(2025, 11, 4, 7), "Europe/London", "07:00 GMT"),
        (datetime(2025, 11, 5, 4, 55), "Asia/Tokyo", "13:55 JST"),
    ],
)
def test_convert_datetime_from_gmt(gmt, timezone, expected):
    local = convert_datetime_to_timezone(gmt, from_tz="GMT", to_tz=timezone)
    assert local.strftime("%H:%M %Z") == expected


@pytest.mark.parametrize(
    "df",
    [pd.DataFrame(), pd.DataFrame({"Instrument": ["AAPL.O"], "Name": ["Apple"]})],
    ids=["empty", "missing-datetime"],
)
def test_missing_datetime_data_is_unchanged(df):
    original = df.copy()
    result = add_timezone_converted_columns(df, "US/Eastern")
    pd.testing.assert_frame_equal(result, original)


def test_add_timezone_converted_columns_with_times():
    df = pd.DataFrame(
        {
            "Event Start Date Time": [
                datetime(2025, 10, 30, 20),
                datetime(2025, 11, 4, 7),
                datetime(2025, 11, 5, 4, 55),
            ]
        }
    )
    result = add_timezone_converted_columns(df, "US/Eastern")
    assert result["Event Start Date Time (GMT)"].dt.hour.tolist() == [20, 7, 4]
    assert result["Event Start Date Time (US/Eastern)"].dt.hour.tolist() == [16, 2, 23]
    assert result["Event Time (US/Eastern)"].tolist() == [
        "04:00 PM EDT",
        "02:00 AM EST",
        "11:55 PM EST",
    ]


def test_mixed_aware_and_naive_times_preserve_exact_sentinel_and_local_date():
    col = "Event Start Date Time"
    df = pd.DataFrame(
        {
            col: [
                "2025-10-30T20:00:00Z",
                "2025-10-30T21:00:00+01:00",
                datetime(2025, 12, 1, 20),
                "2025-10-30T00:00:00Z",
                "2025-10-30 00:00:00.000001",
                None,
                datetime(2025, 10, 30),
            ]
        },
        index=[5, 10, 15, 20, 25, 30, 35],
    )
    result = convert_earnings_times(df)
    assert result["Event Time Display"].tolist() == [
        "16:00 EDT",
        "16:00 EDT",
        "15:00 EST",
        "",
        "20:00 EDT",
        "",
        "",
    ]
    assert result.loc[[20, 30, 35], "Event Time (US/Eastern)"].isna().all()
    assert result.at[5, "Event Time (US/Eastern)"] == "04:00 PM EDT"
    assert result.at[20, "Event Local Date"].isoformat() == "2025-10-30"
    assert result.at[25, "Event Local Date"].isoformat() == "2025-10-29"
    assert result.at[20, f"{col} (US/Eastern)"].hour == 0
    assert result.at[10, f"{col} (GMT)"].hour == 20
    assert list(df) == [col]


def test_convert_datetime_ambiguous_and_spring_forward_dst_transitions():
    # Fall-back ambiguous local time defaults to standard time (EST -> 06:30 UTC)
    fall_back = convert_datetime_to_timezone(
        datetime(2025, 11, 2, 1, 30), from_tz="US/Eastern", to_tz="UTC"
    )
    assert fall_back.strftime("%Y-%m-%d %H:%M %Z") == "2025-11-02 06:30 UTC"

    # Spring-forward nonexistent local time uses pre-transition standard offset (EST -> 07:30 UTC)
    spring_forward = convert_datetime_to_timezone(
        datetime(2025, 3, 9, 2, 30), from_tz="US/Eastern", to_tz="UTC"
    )
    assert spring_forward.strftime("%Y-%m-%d %H:%M %Z") == "2025-03-09 07:30 UTC"


def test_add_timezone_converted_columns_accepts_all_zoneinfo_keys():
    df = pd.DataFrame(
        {"Event Start Date Time": [datetime(2025, 10, 30, 20), datetime(2025, 10, 30)]}
    )
    result = add_timezone_converted_columns(df, "Factory")
    assert result["Event Start Date Time (Factory)"].dt.hour.tolist() == [20, 0]
