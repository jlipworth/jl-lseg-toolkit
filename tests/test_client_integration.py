"""Client integration tests requiring a logged-in LSEG Workspace Desktop."""

from datetime import datetime, timedelta

import pandas as pd
import pytest

from lseg_toolkit.client import LsegEquityClient
from lseg_toolkit.exceptions import DataRetrievalError

pytestmark = pytest.mark.integration


class TestSessionManagement:
    def test_client_auto_open(self):
        client = LsegEquityClient(auto_open=True)
        try:
            assert client.is_open
        finally:
            client.close_session()

    def test_context_manager(self):
        with LsegEquityClient(auto_open=False) as client:
            assert client.is_open
            assert client.get_index_constituents("SPX")
        assert not client.is_open

    def test_manual_session_management(self):
        client = LsegEquityClient(auto_open=False)
        assert not client.is_open
        client.open_session()
        try:
            assert client.is_open
            assert client.get_index_constituents("SPX")
        finally:
            client.close_session()
        assert not client.is_open


class TestIndexConstituents:
    @pytest.mark.parametrize("index_code", LsegEquityClient.get_available_indices())
    def test_index_is_queryable(self, lseg_client_class, index_code):
        bounds = {
            "SPX": (400, 600),
            "SPCY": (550, 650),
            "NDX": (80, 120),
            "DJI": (25, 35),
            "STOXX": (550, 650),
            "STOXX50E": (40, 60),
            "FTSE": (80, 120),
            "GDAXI": (35, 45),
            "FCHI": (35, 45),
            "AEX": (20, 35),
        }
        rics = lseg_client_class.get_index_constituents(index_code)
        assert isinstance(rics, list) and rics
        assert all(isinstance(ric, str) and ric for ric in rics)
        if index_code in bounds:
            low, high = bounds[index_code]
            assert low <= len(rics) <= high
        if index_code == "SPX":
            assert any("." in ric for ric in rics)

    def test_get_index_constituents_market_cap_filter(self, lseg_client_class):
        all_rics = lseg_client_class.get_index_constituents("DJI")
        filtered = lseg_client_class.get_index_constituents(
            "DJI", min_market_cap=100_000
        )
        assert isinstance(filtered, list)
        assert len(filtered) <= len(all_rics)
        assert set(filtered) <= set(all_rics)

    def test_country_filter(self, lseg_client_class):
        """The default screen filters by country, under a header LSEG chooses."""
        everyone = lseg_client_class.get_index_constituents("NDX")
        domestic = lseg_client_class.get_index_constituents("NDX", country="US")
        assert "AAPL.OQ" in domestic
        assert len(everyone) * 0.7 < len(domestic) < len(everyone)

    def test_get_index_constituents_invalid_index(self, lseg_client_class):
        with pytest.raises(DataRetrievalError):
            lseg_client_class.get_index_constituents("INVALID_INDEX")


class TestEarningsData:
    def test_get_earnings_data(self, lseg_client_class):
        today = datetime.now().date()
        start = today - timedelta(days=90)
        end = today + timedelta(days=90)
        df = lseg_client_class.get_earnings_data(
            ["AAPL.O", "MSFT.O", "GOOGL.O"],
            start_date=start.isoformat(),
            end_date=end.isoformat(),
        )
        assert isinstance(df, pd.DataFrame) and not df.empty
        assert {
            "Instrument",
            "Company Common Name",
            "Event Start Date",
            "Event Start Time",
            "Event Start Date Time",
            "Event Title",
        } <= set(df)
        event_type = (
            "Company Event Type" if "Company Event Type" in df else "Event Type"
        )
        assert df[event_type].eq("EarningsReleases").all()
        assert pd.to_datetime(df["Event Start Date"]).dt.date.between(start, end).all()
        for time in df["Event Start Time"].dropna():
            assert ":" in str(time) or str(time) == ""

    def test_releases_are_not_trimmed(self, lseg_client_class):
        """Nearly every company reports within half a year."""
        tickers = lseg_client_class.get_index_constituents("NDX")
        end = datetime.now()
        releases = lseg_client_class.get_earnings_data(
            tickers,
            start_date=(end - timedelta(days=180)).strftime("%Y-%m-%d"),
            end_date=end.strftime("%Y-%m-%d"),
        )
        assert releases["Instrument"].nunique() > len(tickers) * 0.9

    def test_get_earnings_data_empty_result(self, lseg_client_class):
        df = lseg_client_class.get_earnings_data(
            ["AAPL.O"], start_date="2020-01-01", end_date="2020-01-02"
        )
        assert isinstance(df, pd.DataFrame) and df.empty


class TestFinancialData:
    tickers = ["AAPL.O", "MSFT.O"]

    @pytest.fixture(scope="class")
    def company(self, lseg_client_class):
        return lseg_client_class.get_company_data(self.tickers)

    @pytest.fixture(scope="class")
    def ratios(self, lseg_client_class):
        return lseg_client_class.get_financial_ratios(
            self.tickers, include_estimates=True
        )

    @pytest.fixture(scope="class")
    def estimates(self, lseg_client_class):
        return lseg_client_class.get_consensus_estimates(self.tickers, period="NTM")

    def test_get_company_data(self, company):
        assert isinstance(company, pd.DataFrame) and not company.empty
        assert {
            "Instrument",
            "Company Common Name",
            "TRBC Economic Sector Name",
            "Price Close",
            "Company Market Cap",
        } <= set(company)

    def test_get_company_data_with_custom_fields(self, lseg_client_class):
        df = lseg_client_class.get_company_data(
            ["AAPL.O"], fields=["TR.CommonName", "TR.HeadquartersCountry"]
        )
        assert isinstance(df, pd.DataFrame) and not df.empty
        assert "Company Common Name" in df

    def test_get_financial_ratios_with_estimates(self, ratios):
        assert isinstance(ratios, pd.DataFrame) and not ratios.empty
        assert {"P/E (Daily Time Series Ratio)", "P/E"}.intersection(ratios)
        assert {
            "Price To Book Value Per Share (Daily Time Series Ratio)",
            "P/B",
        }.intersection(ratios)
        assert {
            "YTD Total Return",
            "1 Year Total Return",
            "3 Year Total Return",
            "5 Year Total Return",
        } <= set(ratios)
        assert ratios["P/E NTM"].notna().any()
        for field in (
            "P/E NTM",
            "Net Debt to EBITDA NTM",
            "P/FCF LTM",
            "Net Debt % of EV",
        ):
            assert pd.api.types.is_numeric_dtype(ratios[field]), field

    def test_get_financial_ratios_without_estimates(self, lseg_client_class):
        df = lseg_client_class.get_financial_ratios(["AAPL.O"], include_estimates=False)
        assert isinstance(df, pd.DataFrame) and not df.empty
        assert "Earnings Per Share - Mean" not in df

    def test_get_consensus_estimates_ntm(self, estimates):
        assert isinstance(estimates, pd.DataFrame) and not estimates.empty
        assert {"Instrument", "Company Common Name", "Revenue - Mean"} <= set(estimates)

    def test_get_consensus_estimates_fy1(self, lseg_client_class):
        df = lseg_client_class.get_consensus_estimates(["AAPL.O"], period="FY1")
        assert isinstance(df, pd.DataFrame) and not df.empty

    def test_combined_data_retrieval(self, company, ratios, estimates):
        for frame in (company, ratios, estimates):
            assert set(frame["Instrument"]) == set(self.tickers)
        combined = company.merge(
            ratios, on="Instrument", how="outer", suffixes=("", "_ratio")
        ).merge(estimates, on="Instrument", how="outer", suffixes=("", "_est"))
        assert set(combined["Instrument"]) == set(self.tickers)
        assert {
            "Company Common Name",
            "P/E (Daily Time Series Ratio)",
            "Revenue - Mean",
        } <= set(combined)
