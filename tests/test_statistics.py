import pandas as pd
import pytest

from lseg_toolkit.shared.statistics import calculate_sector_breakdown


def test_unknown_sectors_combined_before_statistics():
    df = pd.DataFrame(
        {
            "sector": [
                None,
                float("nan"),
                "",
                "  ",
                " NaN ",
                "nan",
                "Unknown",
                "Energy",
                "Tech",
                "Tech",
            ],
            "cap": [10, 20, 30, 40, 50, 60, 100, None, 50, 100],
        }
    )
    result = calculate_sector_breakdown(df, "sector", "cap", 10)
    assert result == {
        "Unknown": {
            "count": 7,
            "percentage": 70,
            "avg_market_cap": 4.43,
            "median_market_cap": 4,
        },
        "Energy": {"count": 1, "percentage": 10},
        "Tech": {
            "count": 2,
            "percentage": 20,
            "avg_market_cap": 7.5,
            "median_market_cap": 7.5,
        },
    }
    assert sum(row["percentage"] for row in result.values()) == pytest.approx(100)
    assert df.at[0, "sector"] is None


@pytest.mark.parametrize("cap", [None, "missing"])
def test_sector_counts_without_caps(cap):
    df = pd.DataFrame({"sector": pd.Categorical(["Tech", None, " "])})
    result = calculate_sector_breakdown(df, "sector", cap)
    assert result["Unknown"] == {"count": 2, "percentage": pytest.approx(200 / 3)}
    assert result["Tech"]["count"] == 1
    assert calculate_sector_breakdown(df, "absent") == {}


def test_sector_breakdown_preserves_tie_order_and_counts_missing_caps():
    frame = pd.DataFrame(
        {
            "sector": ["Tech", "Energy", "Tech", "Energy", None],
            "cap": pd.Series([10, 20, None, 50, None], dtype="Int64"),
        }
    )
    result = calculate_sector_breakdown(frame, "sector", "cap", 10)
    assert list(result) == ["Tech", "Energy", "Unknown"]
    assert result == {
        "Tech": {
            "count": 2,
            "percentage": 40,
            "avg_market_cap": 1,
            "median_market_cap": 1,
        },
        "Energy": {
            "count": 2,
            "percentage": 40,
            "avg_market_cap": 3.5,
            "median_market_cap": 3.5,
        },
        "Unknown": {"count": 1, "percentage": 20},
    }
