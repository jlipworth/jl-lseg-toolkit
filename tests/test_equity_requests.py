"""The equity reports ask LSEG for no more, and wait no longer, than they need."""

from unittest.mock import patch

import pandas as pd
import pytest

from lseg_toolkit.client import LsegEquityClient, session
from lseg_toolkit.client import earnings as earnings_module
from lseg_toolkit.client.constituents import filter_universe
from lseg_toolkit.equity_screener import EquityScreenerConfig, EquityScreenerPipeline
from lseg_toolkit.exceptions import DataRetrievalError


def sdk(side_effect):
    return patch.object(session.rd, "get_data", side_effect=side_effect)


# --- Country filter ----------------------------------------------------------


def test_country_filter_accepts_the_header_lseg_returns():
    """Seen live on 2026-12-22; the names tested before never appear."""
    data = pd.DataFrame(
        {
            "Instrument": ["AAPL.O", "SHEL.L"],
            "Country ISO Code of Headquarters": ["US", "GB"],
        }
    )
    with sdk([data]):
        assert filter_universe(["AAPL.O", "SHEL.L"], country="us") == ["AAPL.O"]


@pytest.mark.parametrize(
    "country,expected",
    [
        (
            "CH",
            'SCREEN(U(IN(Equity(active,public,primary))),IN(TR.HQCountryCode,"CH"))',
        ),
        (None, "SCREEN(U(IN(Equity(active,public,primary))))"),
    ],
)
def test_screen_leaves_other_countries_on_the_server(country, expected):
    config = EquityScreenerConfig(index=None, country=country)
    data = pd.DataFrame(
        {"Instrument": ["A"], "Country ISO Code of Headquarters": ["CH"]}
    )
    with sdk([data]) as get:
        assert EquityScreenerPipeline(config)._run_screener() == ["A"]
    assert get.call_args.kwargs["universe"] == expected


# --- Slow fields -------------------------------------------------------------

TICKERS = [f"T{i}" for i in range(120)]


def ratios(universe, **_kwargs):
    return pd.DataFrame(
        {
            "Instrument": universe,
            "Price Close": [float(ric[1:]) for ric in universe],
            "Total Return": 1.0,
        }
    )


def test_large_ratio_requests_are_split():
    """Above about 50 names LSEG queues the request and the SDK waits 10 seconds."""
    with sdk(ratios) as get:
        frame = LsegEquityClient(False).get_financial_ratios(TICKERS)
    sizes = sorted(len(call.kwargs["universe"]) for call in get.call_args_list)
    assert sizes == [20, 50, 50]
    assert frame["Instrument"].tolist() == TICKERS
    assert frame["Price Close"].tolist() == list(map(float, range(120)))
    assert frame.index.is_unique


def test_large_screens_are_split():
    pipeline = EquityScreenerPipeline(EquityScreenerConfig())
    with sdk(ratios) as get:
        frame = pipeline._fetch_financial_data(TICKERS)
    assert get.call_count == 3
    assert frame["Instrument"].tolist() == TICKERS


def test_failed_part_is_repeated_once():
    failures = [RuntimeError("Backend error. 400 Bad Request")]

    def flaky(universe, **kwargs):
        if "T50" in universe and failures:
            raise failures.pop()
        return ratios(universe)

    with sdk(flaky) as get:
        frame = LsegEquityClient(False).get_financial_ratios(TICKERS)
    assert get.call_count == 4
    assert frame["Instrument"].tolist() == TICKERS


def test_report_never_continues_without_a_part():
    def broken(universe, **kwargs):
        if "T50" in universe:
            raise RuntimeError("Backend error")
        return ratios(universe)

    with sdk(broken), pytest.raises(DataRetrievalError, match="Backend error"):
        LsegEquityClient(False).get_financial_ratios(TICKERS)


def test_session_repeats_throttled_snapshot_requests():
    with (
        patch.object(session.rd, "open_session"),
        patch.object(session.rd, "get_config") as config,
    ):
        session.SessionManager._open_default_session()
    config.return_value.set_param.assert_called_once_with(
        "apis.data.datagrid.auto-retry", True, auto_create=True
    )


# --- Prices at the last earnings date ----------------------------------------


def events(dates):
    return pd.DataFrame({"Instrument": list(dates), "Event Start Date": dates.values()})


def closes(*, universe, fields, **_kwargs):
    """Answer like LSEG: one unlabelled column per requested date."""
    days = [field.split("SDate=")[1][:10] for field in fields]
    rows = [[ric, *(float(day[-2:]) for day in days)] for ric in universe]
    return pd.DataFrame(rows, columns=["Instrument", *["Price Close"] * len(days)])


def answer(dates):
    def get_data(**kwargs):
        if "TR.EventType" in kwargs["fields"]:
            return events(dates)
        return closes(**kwargs)

    return get_data


def test_all_earnings_dates_share_one_price_request():
    dates = {"A": "2026-01-02", "B": "2026-01-10", "C": "2026-01-04"}
    with sdk(answer(dates)) as get:
        frame = LsegEquityClient(False).get_since_last_earnings_return(
            list(dates), "2026-01-20", current_prices=dict.fromkeys(dates, 20.0)
        )
    assert get.call_count == 2
    prices = frame.set_index("Instrument")["Price at Last Earnings"]
    assert prices.to_dict() == {"A": 2.0, "B": 10.0, "C": 4.0}


def test_price_requests_stay_within_the_cell_limit(monkeypatch):
    monkeypatch.setattr(earnings_module, "MAX_PRICE_CELLS", 8)
    dates = {f"T{i}": f"2026-01-{i + 1:02}" for i in range(6)}
    with sdk(answer(dates)) as get:
        frame = LsegEquityClient(False).get_since_last_earnings_return(
            list(dates), "2026-01-20", current_prices=dict.fromkeys(dates, 20.0)
        )
    requests = [call.kwargs for call in get.call_args_list[1:]]
    assert len(requests) == 3
    assert all(len(r["universe"]) * len(r["fields"]) <= 8 for r in requests)
    assert frame["Price at Last Earnings"].tolist() == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]


def test_unexpected_price_columns_are_not_assigned_to_a_date():
    dates = {"A": "2026-01-02", "B": "2026-01-10"}

    def one_column_short(**kwargs):
        frame = answer(dates)(**kwargs)
        return frame if "TR.EventType" in kwargs["fields"] else frame.iloc[:, :2]

    with sdk(one_column_short):
        frame = LsegEquityClient(False).get_since_last_earnings_return(
            list(dates), "2026-01-20", current_prices=dict.fromkeys(dates, 20.0)
        )
    assert frame.empty


def test_empty_consensus_is_not_requested_again():
    with sdk([pd.DataFrame()]) as get:
        frames = LsegEquityClient(False).get_consensus_estimates_multi(["A"])
    get.assert_called_once()
    assert all(f.empty and "Fiscal Period" in f for f in frames.values())


# --- Earnings releases -------------------------------------------------------


def releases(universe, **_kwargs):
    return pd.DataFrame(
        {
            "Instrument": universe,
            "Event Start Date": "2026-01-05",
            "Company Event Type": "EarningsReleases",
        }
    )


@pytest.mark.parametrize("dates", [{}, {"start_date": "2026-01-01"}])
def test_only_releases_are_requested(dates):
    """LSEG silently trims long answers.

    With every event type requested, 29 of the 147 S&P 500 releases due in the 40
    days from 2026-12-22 arrived. With releases only, all of them did.
    """
    with sdk(releases) as get:
        frame = LsegEquityClient(False).get_earnings_data(["A"], **dates)
    assert get.call_args.kwargs["parameters"]["EventType"] == "RES"
    assert frame["Instrument"].tolist() == ["A"]


def test_lookback_requests_only_releases():
    with sdk(releases) as get:
        LsegEquityClient(False).get_since_last_earnings_return(
            ["A"], "2026-01-20", current_prices={"A": 1.0}
        )
    assert get.call_args_list[0].kwargs["parameters"]["EventType"] == "RES"


def test_releases_for_large_universes_are_requested_in_parts():
    tickers = [f"T{i}" for i in range(450)]
    with sdk(releases) as get:
        frame = LsegEquityClient(False).get_earnings_data(tickers)
    sizes = sorted(len(call.kwargs["universe"]) for call in get.call_args_list)
    assert sizes == [50, 200, 200]
    assert frame["Instrument"].tolist() == tickers
