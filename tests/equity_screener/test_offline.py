"""Historical screen and session lifecycle regressions."""

from datetime import date
from threading import Barrier
from unittest.mock import patch

import pandas as pd
import pytest
from openpyxl import load_workbook

from lseg_toolkit.client import session
from lseg_toolkit.equity_screener import EquityScreenerConfig, EquityScreenerPipeline
from lseg_toolkit.exceptions import (
    ConfigurationError,
    DataRetrievalError,
    DataValidationError,
)


@pytest.mark.parametrize(
    "options",
    [
        {"min_mkt_cap": float("nan")},
        {"max_mkt_cap": float("inf")},
        {"max_mkt_cap": float("-inf")},
    ],
)
def test_finite_bounds(options):
    with pytest.raises(ConfigurationError):
        EquityScreenerConfig(**options)


def test_date_clamp():
    assert (
        EquityScreenerConfig(screen_date="2999-01-01").screen_date
        == date.today().isoformat()
    )


@pytest.mark.parametrize("activism_fails", [False, True])
def test_historical_screen_fetches_financials_and_activism_concurrently(
    tmp_path, activism_fails, caplog
):
    day = "2020-06-01"
    config = EquityScreenerConfig(
        index=".SPX",
        country="US",
        min_mkt_cap=1,
        max_mkt_cap=5,
        screen_date=day,
        output_dir=str(tmp_path),
    )
    constituents = pd.DataFrame({"Constituent RIC": ["A", "B", "C"]})
    filters = pd.DataFrame(
        {
            "Instrument": ["A", "B", "C"],
            "Company Market Cap": ["2000000", "6000000", "3000000"],
            "HQ Country Code": ["US", "US", "GB"],
        }
    )
    financials = pd.DataFrame(
        {
            "Instrument": ["A"],
            "Company Market Cap": ["2000000"],
            "Company Common Name": ["Alpha"],
            "Total Debt": ["120"],
            "Cash and Short Term Investments": ["20"],
            "EBITDA - Mean": ["100"],
            "Price Close": ["5"],
            "Earnings Per Share - Mean": ["0"],
            "Dividend yield": ["2.1"],
        }
    )
    activism = pd.DataFrame(
        {
            "Instrument": ["A"] * 4,
            "Campaign Announcement Date": [
                "2020-02-01",
                "2021-02-01",
                "2020-05-01T18:00:00Z",
                None,
            ],
        }
    )
    both_started = Barrier(2, timeout=5)

    def get_data(*, fields, **_kwargs):
        if fields == ["TR.IndexConstituentRIC"]:
            return constituents
        if fields == ["TR.CompanyMarketCap", "TR.HQCountryCode"]:
            return filters
        both_started.wait()
        if fields == ["TR.PFAnnDate"]:
            if activism_fails:
                raise RuntimeError("campaigns unavailable")
            return activism
        assert "TR.TotalDebt" in fields
        return financials

    with (
        patch.object(session.rd, "open_session") as opened,
        patch.object(session.rd, "close_session") as closed,
        patch.object(session.rd, "get_data", side_effect=get_data) as get,
    ):
        pipeline = EquityScreenerPipeline(config)
        opened.assert_not_called()
        path = pipeline.run()
        opened.assert_called_once()
        closed.assert_called_once()
    calls = [call.kwargs for call in get.call_args_list]
    assert len(calls) == 4
    assert calls[0]["universe"] == ".SPX"
    assert calls[1]["fields"] == ["TR.CompanyMarketCap", "TR.HQCountryCode"]
    assert calls[2]["universe"] == calls[3]["universe"] == ["A"]
    for call in calls:
        if call["fields"] == ["TR.PFAnnDate"]:
            assert call["parameters"] == {"EDate": day}
        else:
            assert call["parameters"] == {"SDate": day, "EDate": day}
    book = load_workbook(path)
    assert book["Summary"]["A1"].value == "Equity Screener Summary"
    headers, values = book["Unknown"].values
    row = dict(zip(headers, values, strict=True))
    if activism_fails:
        assert "campaigns unavailable" in caplog.text
        assert row["Latest Activism Date"] is None
    else:
        assert row["Latest Activism Date"].date() == date(2020, 5, 1)
    assert row["EV/EBITDA NTM"] == 20001
    assert row["P/E NTM"] is None
    assert row["Dividend Yield LTM (%)"] == 2.1


def test_financial_request_failure_propagates_and_closes_session():
    pipeline = EquityScreenerPipeline(EquityScreenerConfig())

    def get_data(*, fields, **_kwargs):
        if fields == ["TR.PFAnnDate"]:
            return pd.DataFrame()
        raise RuntimeError("financials unavailable")

    with (
        patch.object(session.rd, "open_session"),
        patch.object(session.rd, "close_session") as closed,
        patch.object(pipeline, "_run_screener", return_value=["A"]),
        patch.object(session.rd, "get_data", side_effect=get_data),
        pytest.raises(DataRetrievalError, match="financials unavailable"),
    ):
        pipeline.run()
    closed.assert_called_once()


def test_no_index_uses_dated_filters():
    config = EquityScreenerConfig(index=None, screen_date="2020-01-02", min_mkt_cap=1)
    data = pd.DataFrame(
        {
            "Instrument": ["A", "B"],
            "Country Code": ["US", "GB"],
            "Company Market Cap": ["2000000", "3000000"],
        }
    )
    with patch.object(session.rd, "get_data", return_value=data) as get:
        assert EquityScreenerPipeline(config)._run_screener() == ["A"]
    assert get.call_args.kwargs["parameters"] == {
        "SDate": "2020-01-02",
        "EDate": "2020-01-02",
    }


def test_owned_session_closes_on_error():
    with (
        patch.object(session.rd, "open_session"),
        patch.object(session.rd, "close_session") as closed,
        patch.object(session.rd, "get_data", return_value=pd.DataFrame()),
        pytest.raises(DataValidationError),
    ):
        EquityScreenerPipeline(EquityScreenerConfig()).run()
    closed.assert_called_once()
