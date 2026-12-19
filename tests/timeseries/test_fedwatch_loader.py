"""Tests for FedWatch loading and comparison helpers."""

from datetime import date

import pandas as pd
import pytest

from lseg_toolkit.timeseries.prediction_markets.analysis.comparison import (
    compare_markets_to_fedwatch,
)
from lseg_toolkit.timeseries.prediction_markets.fedwatch.loader import (
    build_distribution,
    load_fedwatch_probabilities,
    normalize_fedwatch_frame,
)
from lseg_toolkit.timeseries.prediction_markets.models import Market


class TestFedWatchLoader:
    def test_normalizes_long_format(self):
        df = pd.DataFrame(
            {
                "Date": ["2026-03-14", "2026-03-14"],
                "Meeting Date": ["2026-03-18", "2026-03-18"],
                "Target Range": ["4.25-4.50", "4.50-4.75"],
                "Probability": [75.0, 25.0],
            }
        )

        result = normalize_fedwatch_frame(df)

        assert list(result.columns) == [
            "as_of_date",
            "meeting_date",
            "rate_bucket",
            "probability",
        ]
        assert result["as_of_date"].tolist() == [date(2026, 3, 14), date(2026, 3, 14)]
        assert result["probability"].tolist() == [0.75, 0.25]

    def test_normalizes_wide_format(self):
        df = pd.DataFrame(
            {
                "Date": ["2026-03-14"],
                "4.25-4.50": [60.0],
                "4.50-4.75": [40.0],
            }
        )

        result = normalize_fedwatch_frame(df, meeting_date="2026-03-18")

        assert result["meeting_date"].tolist() == [date(2026, 3, 18), date(2026, 3, 18)]
        assert set(result["rate_bucket"]) == {"4.25-4.50", "4.50-4.75"}

    def test_loads_csv_file(self, tmp_path):
        path = tmp_path / "fedwatch.csv"
        pd.DataFrame(
            {
                "Date": ["2026-03-14"],
                "Meeting Date": ["2026-03-18"],
                "Target Range": ["4.25-4.50"],
                "Probability": [100.0],
            }
        ).to_csv(path, index=False)

        result = load_fedwatch_probabilities(path)

        assert len(result) == 1
        assert result.iloc[0]["probability"] == 1.0

    def test_build_distribution_filters_by_meeting_and_as_of(self):
        df = pd.DataFrame(
            {
                "as_of_date": [date(2026, 3, 14), date(2026, 3, 14)],
                "meeting_date": [date(2026, 3, 18), date(2026, 3, 18)],
                "rate_bucket": ["4.25-4.50", "4.50-4.75"],
                "probability": [0.6, 0.4],
            }
        )

        dist = build_distribution(
            df,
            meeting_date="2026-03-18",
            as_of_date="2026-03-14",
        )

        assert dist == {"4.25-4.50": 0.6, "4.50-4.75": 0.4}


class TestFedWatchComparison:
    def test_compare_markets_to_fedwatch(self):
        markets = [
            Market(
                platform_id=1,
                series_id=1,
                market_ticker="KXFED-26MAR-T4.25",
                platform_market_id="KXFED-26MAR-T4.25",
                title="Rate > 4.25",
                strike_value=4.25,
                last_price=0.40,
            ),
            Market(
                platform_id=1,
                series_id=1,
                market_ticker="KXFED-26MAR-T4.50",
                platform_market_id="KXFED-26MAR-T4.50",
                title="Rate > 4.50",
                strike_value=4.50,
                last_price=0.10,
            ),
        ]
        fedwatch_df = pd.DataFrame(
            {
                "as_of_date": [date(2026, 3, 14), date(2026, 3, 14)],
                "meeting_date": [date(2026, 3, 18), date(2026, 3, 18)],
                "rate_bucket": ["4.25-4.50", "4.50-4.75"],
                "probability": [0.7, 0.3],
            }
        )

        result = compare_markets_to_fedwatch(
            markets,
            fedwatch_df,
            meeting_date="2026-03-18",
            as_of_date="2026-03-14",
        )

        assert result is not None
        assert "brier_score" in result
        assert "pm_dist" in result
        assert "fedwatch_dist" in result


@pytest.mark.parametrize(("scale", "second"), [("percent", 25), ("decimal", 0.25)])
def test_percent_strings_and_mixed_values(scale, second):
    df = pd.DataFrame(
        {"date": ["2026-01-01"], "4.00-4.25": [" 75% "], "4.25-4.50": [second]}
    )
    normalized = normalize_fedwatch_frame(
        df, meeting_date="2026-01-28", probability_scale=scale
    )
    assert normalized["probability"].tolist() == [0.75, 0.25]


def test_distribution_requires_one_meeting_and_one_complete_observation():
    df = normalize_fedwatch_frame(
        pd.DataFrame(
            {
                "date": ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-01"],
                "meeting": ["2026-01-28"] * 3 + ["2026-03-18"],
                "4.00-4.25": [75, 100, 35, 55],
                "4.25-4.50": [25, None, None, 45],
            }
        )
    )
    with pytest.raises(ValueError, match="meeting_date"):
        build_distribution(df)
    assert build_distribution(df, meeting_date="2026-01-28") == {"4.00-4.25": 1}
    assert (
        build_distribution(df, meeting_date="2026-01-28", as_of_date="2026-01-03") == {}
    )
    assert build_distribution(df, meeting_date="2026-03-18") == {
        "4.00-4.25": 0.55,
        "4.25-4.50": 0.45,
    }


def test_comparison_rejects_ladder_spanning_meetings():
    markets = [
        Market(
            platform_id=1,
            market_ticker=str(i),
            platform_market_id=str(i),
            title="rate",
            strike_value=4.0 + i * 0.25,
            last_price=0.5,
            fomc_meeting_id=i,
        )
        for i in (1, 2)
    ]
    with pytest.raises(ValueError, match="single FOMC meeting"):
        compare_markets_to_fedwatch(markets, pd.DataFrame())


@pytest.mark.parametrize("second", [0.395, 0.405])
def test_distribution_includes_exact_rounding_boundaries(second):
    df = pd.DataFrame(
        {
            "as_of_date": [date(2026, 1, 1)] * 2,
            "meeting_date": [date(2026, 1, 28)] * 2,
            "rate_bucket": ["low", "high"],
            "probability": [0.60, second],
        }
    )
    assert build_distribution(df) == pytest.approx(
        {"low": 0.60 / (0.60 + second), "high": second / (0.60 + second)}
    )
