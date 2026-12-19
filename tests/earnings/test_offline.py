"""Offline earnings report regressions."""

from datetime import datetime
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from openpyxl import load_workbook

from lseg_toolkit.client import LsegEquityClient
from lseg_toolkit.earnings import EarningsConfig, EarningsReportPipeline
from lseg_toolkit.earnings.cli import main
from lseg_toolkit.exceptions import ConfigurationError


@pytest.mark.parametrize(
    "options",
    [
        {"min_market_cap": float("nan")},
        {"max_market_cap": float("inf")},
        {"min_market_cap": 0},
        {"min_market_cap": 10, "max_market_cap": 10},
        {"start_date": datetime(2020, 1, 2), "end_date": datetime(2020, 1, 1)},
        {"timezone": "Not/Real"},
    ],
)
def test_invalid_config(options):
    with pytest.raises(ConfigurationError):
        EarningsConfig(**options)


def test_cli_rejects_bad_config(capsys):
    with (
        patch("sys.argv", ["lseg-earnings", "--timezone", "Not/Real"]),
        pytest.raises(SystemExit) as exc,
    ):
        main()
    assert exc.value.code == 1
    assert "Configuration error" in capsys.readouterr().err


def test_earnings_merge_and_company_counts(tmp_path):
    client = MagicMock(spec=LsegEquityClient)
    del client.get_consensus_estimates_multi
    client.get_index_constituents.return_value = ["A", "B"]
    client.get_earnings_data.return_value = pd.DataFrame(
        {
            "Instrument": ["A", "A", "B"],
            "Event Start Date": ["2020-01-02", "2020-01-03", "2020-01-02"],
        }
    )
    client.get_company_data.return_value = pd.DataFrame(
        {
            "Instrument": ["A", "A", "B"],
            "Company Common Name": ["Alpha", "Alpha", "Beta"],
            "Sector": ["Tech", "Tech", "  "],
            "Company Market Cap": ["1000000", "1000000", "3000000"],
            "Price Close": ["2", "2", "3"],
        }
    )
    client.get_financial_ratios.return_value = pd.DataFrame(
        {
            "Instrument": ["A", "A"],
            "TRBC Economic Sector Name": [None, None],
            "P/E NTM": [None, 7],
        }
    )
    client.get_consensus_estimates.side_effect = lambda _tickers, period, **_kwargs: (
        pd.DataFrame(
            {"Instrument": ["A", "A"], "Revenue - Mean": [5, 6], "Unused": [7, 8]}
        )
        if period == "FY1"
        else pd.DataFrame()
    )
    client.get_since_last_earnings_return.return_value = pd.DataFrame(
        {"Instrument": ["A", "A"], "Since Last Earnings Return": [2, 3]}
    )
    pipeline = EarningsReportPipeline(
        EarningsConfig(
            output_dir=str(tmp_path),
            start_date=datetime(2020, 1, 2),
            end_date=datetime(2020, 1, 3),
        ),
        client=client,
    )
    path = pipeline.run()
    client.open_session.assert_not_called()
    client.close_session.assert_not_called()
    client.__enter__.assert_not_called()
    assert client.get_financial_ratios.call_args.kwargs["as_of_date"] == "2020-01-01"
    prices = client.get_since_last_earnings_return.call_args.kwargs["current_prices"]
    assert prices.to_dict() == {"A": 2, "B": 3}
    book = load_workbook(path)
    assert book.sheetnames == ["Summary", "Tech", "Unknown"]
    summary = {row[0]: row[1] for row in book["Summary"].values}
    assert summary["Total Companies"] == 2
    assert summary["Avg Market Cap (M)"] == 2
    assert summary["Tech"] == summary["Unknown"] == 1
    assert [cell.value for cell in book["Tech"]["A"] if cell.value] == [
        "Ticker",
        "A",
        "A",
    ]
    assert book["Tech"]["H2"].value == 0.02
    assert book["Unknown"]["A2"].value == "B"


def test_combined_consensus_matches_legacy_earnings_merge():
    client = MagicMock(spec=LsegEquityClient)
    client.get_earnings_data.return_value = pd.DataFrame(
        {
            "Instrument": ["A", "B", "A"],
            "Company Common Name": ["Alpha", "Beta", "Alpha"],
        }
    )
    client.get_financial_ratios.return_value = pd.DataFrame(
        {
            "Instrument": ["A", "B"],
            "Sector": ["Tech", "Energy"],
            "Price Close": [1, 2],
            "Company Market Cap": [100, 200],
        }
    )
    client.get_since_last_earnings_return.return_value = pd.DataFrame()
    estimates = {
        "FQ1": pd.DataFrame(
            {
                "Instrument": ["B", "A"],
                "Revenue - Mean": [20, 10],
                "Fiscal Period": ["Q1 2020", "Q2 2020"],
            }
        ),
        "FY1": pd.DataFrame(
            {
                "Instrument": ["A", "B"],
                "Revenue - Mean": [40, 80],
                "Fiscal Period": ["FY2020", "FY2021"],
            }
        ),
    }
    client.get_consensus_estimates_multi.return_value = estimates
    pipeline = EarningsReportPipeline(
        EarningsConfig(start_date=datetime(2020, 1, 2), end_date=datetime(2020, 1, 3)),
        client,
    )
    combined = pipeline._fetch_earnings_data(["A", "B", "C"])
    client.get_consensus_estimates_multi.assert_called_once_with(
        ["A", "B"], ("FQ1", "FY1"), as_of_date="2020-01-01", include_company_name=False
    )
    client.get_consensus_estimates.assert_not_called()
    assert combined["FQ1_Revenue - Mean"].tolist() == [10, 20, 10]
    assert combined["FY1_Revenue - Mean"].tolist() == [40, 80, 40]
    del client.get_consensus_estimates_multi
    client.get_consensus_estimates.side_effect = lambda _, period, **_kwargs: estimates[
        period
    ]
    legacy = pipeline._fetch_earnings_data(["A", "B", "C"])
    assert client.get_consensus_estimates.call_count == 2
    pd.testing.assert_frame_equal(combined, legacy)


def test_empty_optional_enrichments_and_no_redundant_snapshot():
    client = MagicMock(spec=LsegEquityClient)
    client.get_earnings_data.return_value = pd.DataFrame({"Instrument": ["A"]})
    client.get_financial_ratios.return_value = pd.DataFrame(
        {
            "Instrument": ["A"],
            "Company Common Name": ["Alpha"],
            "Price Close": ["1"],
            "Company Market Cap": ["2"],
            "Sector": ["Energy"],
        }
    )
    client.get_consensus_estimates_multi.return_value = {
        "FQ1": pd.DataFrame(),
        "FY1": pd.DataFrame(),
    }
    client.get_since_last_earnings_return.return_value = pd.DataFrame()
    pipeline = EarningsReportPipeline(EarningsConfig(), client)
    frame = pipeline._fetch_earnings_data(["A"])
    assert frame["TRBC Economic Sector Name"].tolist() == ["Energy"]
    client.get_company_data.assert_not_called()
    client.get_financial_ratios.return_value = client.get_company_data.return_value = (
        pd.DataFrame()
    )
    frame = pipeline._process_data(pipeline._fetch_earnings_data(["A"]))
    assert frame["TRBC Economic Sector Name"].tolist() == ["Unknown"]


def test_empty_report_owns_session(tmp_path):
    with (
        patch("lseg_toolkit.client.session.rd.open_session") as opened,
        patch("lseg_toolkit.client.session.rd.close_session") as closed,
        patch(
            "lseg_toolkit.client.session.rd.get_data", return_value=pd.DataFrame()
        ) as get,
    ):
        pipeline = EarningsReportPipeline(EarningsConfig(output_dir=str(tmp_path)))
        opened.assert_not_called()
        path = pipeline.run()
        opened.assert_called_once()
        get.assert_called_once()
        closed.assert_called_once()
    assert load_workbook(path).sheetnames == ["Summary"]


@pytest.mark.parametrize(
    ("last_release", "price_dates", "expected_return"),
    [("2019-11-01", ["2019-11-01"], 0.5), ("2020-01-01", [], 0)],
)
def test_real_pipeline_with_mock_sdk_uses_local_date_and_cached_price(
    tmp_path, last_release, price_dates, expected_return
):
    day = "2020-01-02"

    def get_data(*, fields, **_kwargs):
        if fields == ["TR.IndexConstituentRIC"]:
            return pd.DataFrame({"Constituent RIC": ["A"]})
        if "TR.EventStartDateTime" in fields:
            return pd.DataFrame(
                {
                    "Instrument": ["A"],
                    "Company Common Name": ["Alpha"],
                    "Event Start Date": [day],
                    "Event Start Date Time": [
                        pd.Timestamp("2020-01-02 01:00", tz="UTC")
                    ],
                    "Event Type": ["EarningsReleases"],
                }
            )
        if "TR.TotalDebt" in fields:
            return pd.DataFrame(
                {
                    "Instrument": ["A"],
                    "TRBC Economic Sector Name": ["Energy"],
                    "Company Market Cap": ["2000000"],
                    "Price Close": ["6"],
                    "Total Return": [12.5],
                    "Earnings Per Share - Mean": ["0"],
                }
            )
        if "TR.RevenueMean(Period=FQ1)" in fields:
            block = [
                "Revenue - Mean",
                "EBITDA - Mean",
                "Earnings Per Share - Mean",
                "Period End Date",
            ]
            return pd.DataFrame(
                [["A", 10, 2, 1, "2020-03-31", 40, 8, 4, "2020-12-31"]],
                columns=["Instrument", *block, *block],
            )
        if fields == ["TR.EventStartDate", "TR.EventType"]:
            return pd.DataFrame(
                {"Instrument": ["A"], "Event Start Date": [last_release]}
            )
        if fields == ["TR.PriceClose"]:
            return pd.DataFrame({"Instrument": ["A"], "Price Close": ["4"]})
        return pd.DataFrame()

    config = EarningsConfig(
        start_date=datetime(2020, 1, 2),
        end_date=datetime(2020, 1, 2),
        timezone="US/Pacific",
        output_dir=str(tmp_path),
    )
    with (
        patch("lseg_toolkit.client.session.rd.open_session"),
        patch("lseg_toolkit.client.session.rd.close_session"),
        patch("lseg_toolkit.client.session.rd.get_data", side_effect=get_data) as get,
    ):
        path = EarningsReportPipeline(config).run()
    assert get.call_count == 5 + len(price_dates)
    fields = [call.kwargs["fields"] for call in get.call_args_list]
    assert sum("TR.CommonName" in request for request in fields) == 1
    assert sum("TR.PriceClose" in request for request in fields) == 1 + len(price_dates)
    assert [
        "TR.RevenueMean(Period=FQ1)",
        "TR.EBITDAMean(Period=FQ1)",
        "TR.EPSMean(Period=FQ1)",
        "TR.EPSMean(Period=FQ1).periodenddate",
        "TR.RevenueMean(Period=FY1)",
        "TR.EBITDAMean(Period=FY1)",
        "TR.EPSMean(Period=FY1)",
        "TR.EPSMean(Period=FY1).periodenddate",
    ] in fields
    price_calls = [
        call
        for call in get.call_args_list
        if call.kwargs["fields"] == ["TR.PriceClose"]
    ]
    assert [c.kwargs["parameters"]["EDate"] for c in price_calls] == price_dates
    sheet = load_workbook(path)["Energy"]
    assert sheet["C2"].value == datetime(2020, 1, 1)
    assert sheet["D2"].value == "05:00 PM PST"
    assert sheet["H2"].value == expected_return
    assert {row[1]: row[2] for row in sheet.values}["  P/E (NTM)"] == "N/A"


def test_company_fallback_recalculates_valuation_and_fills_missing_name():
    client = MagicMock(spec=LsegEquityClient)
    client.get_earnings_data.return_value = pd.DataFrame({"Instrument": ["A", "B"]})
    client.get_financial_ratios.return_value = pd.DataFrame(
        {
            "Instrument": ["A", "B"],
            "Company Common Name": ["Alpha", None],
            "Sector": ["Energy", "Tech"],
            "Price Close": [None, 15],
            "Company Market Cap": [None, 200],
            "Total Debt": [30, 50],
            "Cash and Short Term Investments": [10, 20],
            "Earnings Per Share - Mean": [2, 3],
            "EBITDA - Mean": [15, 23],
        }
    )
    client.get_company_data.return_value = pd.DataFrame(
        {
            "Instrument": ["A", "B"],
            "Company Common Name": ["Alpha", "Beta"],
            "Price Close": ["20", "99"],
            "Company Market Cap": ["100", "999"],
        }
    )
    client.get_consensus_estimates_multi.return_value = {
        "FQ1": pd.DataFrame(),
        "FY1": pd.DataFrame(),
    }
    client.get_since_last_earnings_return.return_value = pd.DataFrame()
    pipeline = EarningsReportPipeline(EarningsConfig(), client)
    frame = pipeline._fetch_earnings_data(["A", "B"])
    assert client.get_company_data.call_args.args[0] == ["A", "B"]
    assert frame["Company Common Name"].tolist() == ["Alpha", "Beta"]
    assert frame["P/E NTM"].tolist() == [10, 5]
    assert frame["Enterprise Value"].tolist() == [120, 230]
    assert frame["EV/EBITDA NTM"].tolist() == [8, 10]
