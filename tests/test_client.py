"""Tests for LSEG client."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from lseg_toolkit.client import LsegEquityClient, session
from lseg_toolkit.exceptions import (
    ConfigurationError,
    DataRetrievalError,
    DataValidationError,
    SessionError,
)


def test_client_initialization():
    client = LsegEquityClient(auto_open=False)
    assert not client.is_open


def test_all_indices_have_required_fields():
    indices = LsegEquityClient.get_available_indices()
    assert indices
    for code, info in indices.items():
        for field in ("name", "region", "description"):
            assert info.get(field), f"{code} missing or empty {field}"


@pytest.mark.parametrize("code", ["SPX", "GDAXI", "NDX"])
def test_index_prefix_consistency(code):
    client = LsegEquityClient(auto_open=False)
    data = pd.DataFrame({"Constituent RIC": ["A", "B"]})
    with patch.object(session.rd, "get_data", return_value=data) as get:
        for symbol in (code, f".{code}"):
            assert client.get_index_constituents(symbol) == ["A", "B"]
            assert get.call_args.kwargs["universe"] == f".{code}"


@pytest.mark.parametrize(
    "state", ["Closed", "OpenState.Closed", session.rd.OpenState.Closed]
)
def test_closed_session_rejected(state):
    client = LsegEquityClient(auto_open=False)
    with (
        patch.object(
            session.rd, "open_session", return_value=SimpleNamespace(open_state=state)
        ),
        pytest.raises(SessionError, match="closed"),
    ):
        client.open_session()
    assert not client.is_open
    assert session._session_users == 0


@pytest.mark.parametrize("sdk_session", [None, MagicMock()])
def test_nested_sessions_and_manual_refcounts(sdk_session):
    client = LsegEquityClient(auto_open=False)
    with (
        patch.object(session.rd, "open_session", return_value=sdk_session) as opened,
        patch.object(session.rd, "close_session") as closed,
    ):
        with client:
            with client:
                assert session._session_users == 1
            assert client.is_open
            other = LsegEquityClient()
            other.open_session()
            assert session._session_users == 2
        assert not client.is_open and other.is_open
        closed.assert_not_called()
        other.close_session()
        other.close_session()
        closed.assert_called_once()
        opened.assert_called_once()
    assert session._session_users == 0


@pytest.mark.parametrize(
    ("kwargs", "data"),
    [
        ({"min_market_cap": 1}, None),
        ({"max_market_cap": 10}, pd.DataFrame()),
        (
            {"min_market_cap": 1},
            pd.DataFrame({"Instrument": ["A"], "Company Market Cap": ["bad"]}),
        ),
        ({"min_market_cap": 1}, pd.DataFrame({"Instrument": ["A"]})),
        ({"country": "US"}, pd.DataFrame({"Instrument": ["A"]})),
        ({"country": "US"}, RuntimeError("failure")),
    ],
)
def test_filter_failure_does_not_return_unfiltered(kwargs, data):
    with (
        patch.object(
            session.rd,
            "get_data",
            side_effect=[pd.DataFrame({"Constituent RIC": ["A"]}), data],
        ),
        pytest.raises((DataRetrievalError, DataValidationError)),
    ):
        LsegEquityClient(False).get_index_constituents("SPX", **kwargs)


def test_valid_empty_filter():
    with patch.object(
        session.rd,
        "get_data",
        side_effect=[
            pd.DataFrame({"Constituent RIC": ["A"]}),
            pd.DataFrame({"Instrument": ["A"], "Company Market Cap": ["100"]}),
        ],
    ):
        assert (
            LsegEquityClient(False).get_index_constituents("SPX", min_market_cap=1)
            == []
        )


def test_inline_two_year_return_uses_one_snapshot_and_masks_recent_ipos():
    df = pd.DataFrame(
        {
            "Instrument": ["A", "B", "C"],
            "IPO Date": ["2018-01-01", "2018-01-02", None],
            "Total Return": [44.258915, 29.719495, None],
        }
    )
    with patch.object(session.rd, "get_data", return_value=df) as get:
        data = LsegEquityClient(False).get_financial_ratios(
            ["A", "B", "C"], as_of_date="2020-01-01"
        )
    get.assert_called_once()
    assert (
        "TR.TotalReturn(SDate=2018-01-01,EDate=2020-01-01)"
        in get.call_args.kwargs["fields"]
    )
    assert get.call_args.kwargs["parameters"] == {
        "SDate": "2020-01-01",
        "EDate": "2020-01-01",
    }
    assert "Total Return" not in data
    assert data.loc[0, "2 Year Total Return"] == 44.258915
    assert data.loc[1:, "2 Year Total Return"].isna().all()


def test_historical_ratios_and_ipo_age():
    df = pd.DataFrame(
        {
            "Instrument": ["A", "B", "C"],
            "Company Market Cap": ["100"] * 3,
            "TRBC Economic Sector": ["Energy", "Financials", None],
            "Total Debt": ["30", "30", "0"],
            "Cash and Short Term Investments": ["10", "10", "100"],
            "EBITDA - Mean": ["-10", "10", "0"],
            "Earnings Per Share - Mean": ["2", "1", "inf"],
            "Price Close": ["6"] * 3,
            "Operating Cash Flow": ["30", "30", "10"],
            "Capital Expenditures": ["-10", "10", "10"],
            "Dividend yield": ["1", "0", "-inf"],
            "IPO Date": ["2017-01-01T00:00:00Z", "2019-12-01", None],
            "1 Year Total Return": ["5"] * 3,
        }
    )
    returns = pd.DataFrame(
        {"Instrument": ["A", "B", "C", "A"], "Total Return": ["20", "10", "7", "25"]}
    )
    with patch.object(session.rd, "get_data", side_effect=[df, returns]) as get:
        data = LsegEquityClient(False).get_financial_ratios(
            ["A", "B", "C"], as_of_date="2020-01-01"
        )
    assert get.call_count == 2
    assert get.call_args_list[1].kwargs["fields"] == ["TR.TotalReturn"]
    assert get.call_args_list[0].kwargs["parameters"] == {
        "SDate": "2020-01-01",
        "EDate": "2020-01-01",
    }
    assert get.call_args_list[1].kwargs["parameters"] == {
        "SDate": "2018-01-01",
        "EDate": "2020-01-01",
    }
    assert len(data) == 3
    assert data.loc[0, "EV/EBITDA NTM"] == -12
    assert data.loc[0, "P/FCF LTM"] == 5
    assert data.loc[0, "2 Year Total Return"] == 20
    assert data.loc[0, "Dividend Yield"] == 1
    assert (
        data.loc[
            1,
            [
                "1 Year Total Return",
                "2 Year Total Return",
                "Net Debt",
                "EV/EBITDA NTM",
                "Free Cash Flow",
                "P/FCF LTM",
            ],
        ]
        .isna()
        .all()
    )
    assert (
        data.loc[
            2,
            [
                "P/E NTM",
                "Net Debt % of EV",
                "EV/EBITDA NTM",
                "Net Debt to EBITDA NTM",
                "P/FCF LTM",
                "Dividend Yield",
            ],
        ]
        .isna()
        .all()
    )


@pytest.mark.parametrize(
    ("period", "end", "label"),
    [("FQ1", "2020-12-31", "Q4 2020"), ("FY1", "2020-06-30", "FY2020")],
)
def test_fiscal_period_labels(period, end, label):
    with patch.object(
        session.rd,
        "get_data",
        return_value=pd.DataFrame({"Instrument": ["A"], "Period End Date": [end]}),
    ):
        data = LsegEquityClient(False).get_consensus_estimates(["A"], period)
    assert data.loc[0, "Fiscal Period"] == label


@pytest.mark.parametrize("include_name", [True, False])
def test_multi_consensus_splits_duplicate_headers(include_name):
    shared = {"Instrument": ["A", "B"]}
    if include_name:
        shared["Company Common Name"] = ["Alpha", "Beta"]
    quarter = pd.DataFrame(
        {
            "Revenue - Mean": [10, 20],
            "EBITDA - Mean": [2, 4],
            "Earnings Per Share - Mean": [0.5, 1.0],
            "Period End Date": ["2020-12-31", None],
        }
    )
    year = pd.DataFrame(
        {
            "Revenue - Mean": [40, 80],
            "EBITDA - Mean": [8, 16],
            "Earnings Per Share - Mean": [2.0, 4.0],
            "Period End Date": ["2021-06-30", "2020-12-31"],
        }
    )
    response = pd.concat([pd.DataFrame(shared), quarter, year], axis=1)
    with patch.object(session.rd, "get_data", return_value=response) as get:
        results = LsegEquityClient(False).get_consensus_estimates_multi(
            ["A", "B"], as_of_date="2020-11-30", include_company_name=include_name
        )
    fields = ["TR.CommonName"] if include_name else []
    for period in ("FQ1", "FY1"):
        fields.extend(
            [
                f"TR.RevenueMean(Period={period})",
                f"TR.EBITDAMean(Period={period})",
                f"TR.EPSMean(Period={period})",
                f"TR.EPSMean(Period={period}).periodenddate",
            ]
        )
    get.assert_called_once_with(
        universe=["A", "B"],
        fields=fields,
        parameters={"SDate": "2020-11-30", "EDate": "2020-11-30"},
    )
    assert list(results) == ["FQ1", "FY1"]
    for period, block, labels in [
        ("FQ1", quarter, ["Q4 2020", "N/A"]),
        ("FY1", year, ["FY2021", "FY2020"]),
    ]:
        expected = pd.concat([pd.DataFrame(shared), block], axis=1)
        expected["Period End Date"] = pd.to_datetime(expected["Period End Date"])
        expected["Fiscal Period"] = labels
        pd.testing.assert_frame_equal(results[period], expected)


def test_multi_consensus_keeps_custom_period_order_and_rolling_schema():
    means = ["Revenue - Mean", "EBITDA - Mean", "Earnings Per Share - Mean"]
    response = pd.DataFrame(
        [
            [
                "A",
                "Alpha",
                40,
                8,
                4,
                "2022-06-30",
                30,
                6,
                3,
                None,
                10,
                2,
                1,
                "2021-04-10",
            ]
        ],
        columns=["Instrument", "Company Common Name"] + [*means, "Period End Date"] * 3,
    )
    periods = ("FY2", "NTM", "FQ2")
    with patch.object(session.rd, "get_data", return_value=response) as get:
        results = LsegEquityClient(False).get_consensus_estimates_multi(["A"], periods)
    get.assert_called_once()
    assert tuple(results) == periods
    assert results["FY2"]["Fiscal Period"].tolist() == ["FY2022"]
    assert results["FQ2"]["Fiscal Period"].tolist() == ["Apr 2021"]
    assert list(results["NTM"]) == ["Instrument", "Company Common Name", *means]
    assert results["NTM"]["Revenue - Mean"].tolist() == [30]


@pytest.mark.parametrize("reordered", [True, False])
def test_multi_consensus_falls_back_for_unexpected_layout(reordered):
    block = [
        "Revenue - Mean",
        "EBITDA - Mean",
        "Earnings Per Share - Mean",
        "Period End Date",
    ]
    columns = ["Instrument", *block, *block]
    if reordered:
        columns[1], columns[2] = columns[2], columns[1]
    else:
        columns.pop(2)
    malformed = pd.DataFrame([["A", *range(len(columns) - 1)]], columns=columns)
    single = pd.DataFrame({"Instrument": ["A"], "Period End Date": ["2020-12-31"]})
    with patch.object(
        session.rd, "get_data", side_effect=[malformed, single.copy(), single.copy()]
    ) as get:
        results = LsegEquityClient(False).get_consensus_estimates_multi(
            ["A"], as_of_date="2020-10-01", include_company_name=False
        )
    assert get.call_count == 3
    for request, period in zip(get.call_args_list[1:], ("FQ1", "FY1"), strict=True):
        assert request.kwargs["fields"][0] == f"TR.RevenueMean(Period={period})"
        assert request.kwargs["parameters"] == {
            "SDate": "2020-10-01",
            "EDate": "2020-10-01",
        }
    assert results["FQ1"]["Fiscal Period"].tolist() == ["Q4 2020"]
    assert results["FY1"]["Fiscal Period"].tolist() == ["FY2020"]


def test_multi_consensus_empty_or_invalid_input_skips_sdk():
    client = LsegEquityClient(False)
    with patch.object(session.rd, "get_data") as get:
        assert client.get_consensus_estimates_multi(["A"], ()) == {}
        frames = client.get_consensus_estimates_multi([])
        assert list(frames) == ["FQ1", "FY1"]
        assert all(
            frame.empty and "Fiscal Period" in frame for frame in frames.values()
        )
        with pytest.raises(ConfigurationError):
            client.get_consensus_estimates_multi(["A"], ("FQ1", "invalid"))
    get.assert_not_called()


@pytest.mark.parametrize(
    ("tickers", "response"),
    [([], None), (["A"], None), (["A"], pd.DataFrame())],
    ids=["empty-input", "none-response", "empty-response"],
)
def test_empty_schemas(tickers, response):
    client = LsegEquityClient(False)
    with patch.object(session.rd, "get_data", return_value=response) as get:
        for frame, field in [
            (client.get_company_data(tickers), "Company Market Cap"),
            (client.get_financial_ratios(tickers), "EV/EBITDA NTM"),
            (client.get_consensus_estimates(tickers, "FQ1"), "Fiscal Period"),
            (
                client.get_earnings_data(tickers, convert_timezone="Asia/Tokyo"),
                "Event Time (Asia/Tokyo)",
            ),
        ]:
            assert frame.empty and {"Instrument", field}.issubset(frame.columns)
        assert list(client.get_since_last_earnings_return(tickers)) == [
            "Instrument",
            "Last Earnings Date",
            "Price at Last Earnings",
            "Since Last Earnings Return",
        ]
        if not tickers:
            get.assert_not_called()


@pytest.mark.parametrize("close", ["4", "0", None])
def test_batched_earnings_return(close):
    events = pd.DataFrame(
        {
            "Instrument": ["A", "A", "A", "B", "C", "A"],
            "Event Start Date": [
                "2020-01-01",
                "2020-01-02",
                None,
                "2020-01-02",
                "bad",
                "2020-01-03",
            ],
            "Event Type": ["EarningsReleases"] * 5 + ["Other"],
        }
    )
    prices = pd.DataFrame({"Instrument": ["A", "B"], "Price Close": [close, close]})
    reference = pd.DataFrame({"Instrument": ["A", "B"], "Price Close": ["5", "3"]})
    with patch.object(session.rd, "get_data", side_effect=[events, prices]) as get:
        data = LsegEquityClient(False).get_since_last_earnings_return(
            ["A", "B", "C"], "2020-01-10", reference_prices=reference
        )
    assert get.call_count == 2
    assert get.call_args.kwargs["universe"] == ["A", "B"]
    assert get.call_args.kwargs["fields"] == [
        "TR.PriceClose(SDate=2020-01-02,EDate=2020-01-02)"
    ]
    assert list(data) == [
        "Instrument",
        "Last Earnings Date",
        "Price at Last Earnings",
        "Since Last Earnings Return",
    ]
    if close == "4":
        assert data["Since Last Earnings Return"].tolist() == [25, -25]
    else:
        assert data.empty


@pytest.mark.parametrize(
    "snapshot", [{"B": 3.0, "A": 5.0}, pd.Series({"B": 3.0, "A": 5.0})]
)
def test_snapshot_closes_skip_current_request_and_match_sdk_returns(snapshot):
    tickers = ["A", "B"]
    client = LsegEquityClient(False)

    release = "TR.PriceClose(SDate=2020-01-02,EDate=2020-01-02)"

    def get_data(*, universe, fields, parameters=None):
        assert universe == tickers
        if fields == ["TR.EventStartDate", "TR.EventType"]:
            return pd.DataFrame(
                {"Instrument": tickers, "Event Start Date": ["2020-01-02"] * 2}
            )
        if fields == ["TR.PriceClose"]:
            assert parameters["SDate"] == "2020-01-10"
            prices = [5, 3]
        else:
            assert fields == [release]
            prices = [4, 4]
        return pd.DataFrame({"Instrument": tickers, "Price Close": prices})

    with patch.object(session.rd, "get_data", side_effect=get_data) as get:
        expected = client.get_since_last_earnings_return(tickers, "2020-01-10")
        assert get.call_count == 3
        get.reset_mock()
        actual = client.get_since_last_earnings_return(
            tickers, "2020-01-10", current_prices=snapshot
        )
    assert get.call_count == 2
    assert get.call_args.kwargs["fields"] == [release]
    assert actual["Since Last Earnings Return"].tolist() == [25, -25]
    pd.testing.assert_frame_equal(actual, expected)


def test_snapshot_day_release_reuses_close_and_skips_missing_prices():
    events = pd.DataFrame({"Instrument": ["A"], "Event Start Date": ["2020-01-10"]})
    with patch.object(session.rd, "get_data", return_value=events) as get:
        result = LsegEquityClient(False).get_since_last_earnings_return(
            ["A", "B", "C"], "2020-01-10", current_prices={"A": 10, "B": float("nan")}
        )
    get.assert_called_once()
    assert get.call_args.kwargs["universe"] == ["A"]
    assert result["Price at Last Earnings"].tolist() == [10]
    assert result["Since Last Earnings Return"].tolist() == [0]


@pytest.mark.parametrize("period", ["NTM", "FQ2", "FY2"])
def test_consensus_company_name_is_optional(period):
    client = LsegEquityClient(False)
    with patch.object(session.rd, "get_data", return_value=None) as get:
        default = client.get_consensus_estimates(["A"], period)
        assert get.call_args.kwargs["fields"][0] == "TR.CommonName"
        unnamed = client.get_consensus_estimates(
            ["A"], period, include_company_name=False
        )
        assert "TR.CommonName" not in get.call_args.kwargs["fields"]
    assert list(unnamed) == list(default.drop(columns="Company Common Name"))
    assert ("Fiscal Period" in unnamed) == (period != "NTM")


@pytest.mark.parametrize("price", [0, -5])
def test_since_last_earnings_rejects_nonpositive_supplied_prices(price):
    events = pd.DataFrame(
        {
            "Instrument": ["A", "B"],
            "Event Start Date": pd.to_datetime(["2025-01-10", "2025-01-10"]),
            "Company Event Type": ["EarningsReleases", "EarningsReleases"],
        }
    )
    history = pd.DataFrame({"Instrument": ["A", "B"], "Price Close": [100.0, 200.0]})
    with patch.object(session.rd, "get_data", side_effect=[events, history]) as get:
        result = LsegEquityClient(False).get_since_last_earnings_return(
            ["A", "B"], "2025-01-20", current_prices={"A": price, "B": 220.0}
        )
    assert get.call_args_list[0].kwargs["universe"] == ["B"]
    assert result["Instrument"].tolist() == ["B"]
    assert result["Since Last Earnings Return"].iloc[0] == pytest.approx(10.0)
