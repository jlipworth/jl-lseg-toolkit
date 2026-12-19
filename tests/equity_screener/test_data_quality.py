"""Live checks for the equity screener's processed output."""

import pytest

from lseg_toolkit.equity_screener import EquityScreenerConfig, EquityScreenerPipeline

pytestmark = pytest.mark.integration

NON_FINANCIALS = [
    "AAPL.O",
    "MSFT.O",
    "GOOGL.O",
    "AMZN.O",
    "TSLA.O",
    "JNJ.N",
    "PG.N",
    "XOM.N",
    "WMT.N",
    "HD.N",
]
FINANCIALS = ["JPM.N", "BAC.N"]
DEBT_RATIOS = ["Net Debt to EBITDA NTM", "Net Debt % of EV"]


@pytest.fixture(scope="module")
def screener_data():
    pipeline = EquityScreenerPipeline(EquityScreenerConfig(index=None, country=None))
    rics = NON_FINANCIALS + FINANCIALS
    with pipeline.client:
        df = pipeline._fetch_financial_data(rics)
        activism = pipeline._fetch_activism_data(rics)
        return pipeline._process_data(df, activism).set_index(
            "RIC", verify_integrity=True
        )


def test_all_companies_fetched(screener_data):
    assert set(screener_data.index) == set(NON_FINANCIALS + FINANCIALS)


def test_basic_fields_populated(screener_data):
    assert screener_data["Company Name"].notna().all()
    for field in ("Mkt Cap ($M)", "Share Price"):
        assert screener_data[field].notna().all(), field
        assert screener_data[field].ne(0).all(), field


def test_valuation_ratios_for_non_financials(screener_data):
    fields = ["P/E LTM", "P/E NTM", "EV/EBITDA NTM", "P/B"]
    assert set(fields) <= set(screener_data)
    ratios = screener_data.loc[NON_FINANCIALS, fields]
    for field in fields:
        invalid = ratios[field].isna() | ratios[field].eq(0)
        assert not invalid.any(), ratios.loc[invalid, field]
    assert ratios["EV/EBITDA NTM"].between(0, 200, inclusive="neither").all()


def test_financial_companies_show_na(screener_data):
    metrics = screener_data.loc[FINANCIALS, ["EV/EBITDA NTM", *DEBT_RATIOS]]
    assert metrics.isna().all().all(), metrics


def test_debt_metrics_consistency(screener_data):
    metrics = screener_data.loc[NON_FINANCIALS, DEBT_RATIOS]
    assert metrics.notna().any().all(), metrics


@pytest.mark.parametrize("field", ["1 Yr Return (%)", "YTD Return (%)"])
def test_returns_populated(screener_data, field):
    assert field in screener_data
    assert screener_data[field].isna().sum() <= 2
