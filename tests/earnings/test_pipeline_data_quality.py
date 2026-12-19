"""Live checks for the earnings pipeline's processed output."""

from datetime import datetime, timedelta

import pytest

from lseg_toolkit.earnings import EarningsConfig, EarningsReportPipeline

pytestmark = pytest.mark.integration

NON_FINANCIALS = ["AAPL.O", "MSFT.O", "GOOGL.O", "AMZN.O"]
FINANCIALS = ["JPM.N"]


@pytest.fixture(scope="module")
def pipeline_data():
    today = datetime.now()
    config = EarningsConfig(
        start_date=today - timedelta(days=90), end_date=today + timedelta(days=90)
    )
    pipeline = EarningsReportPipeline(config)
    with pipeline.client:
        events = pipeline._fetch_earnings_data(NON_FINANCIALS + FINANCIALS)
        return pipeline._process_data(events).set_index("Instrument")


def test_all_companies_have_data(pipeline_data):
    assert set(pipeline_data.index) == set(NON_FINANCIALS + FINANCIALS)


def test_basic_fields_populated(pipeline_data):
    assert pipeline_data["Company Common Name"].notna().all()
    for field in ("Company Market Cap", "Price Close"):
        assert pipeline_data[field].notna().all(), field
        assert pipeline_data[field].ne(0).all(), field


def test_financial_metrics_for_non_financials(pipeline_data):
    fields = [
        "P/E (Daily Time Series Ratio)",
        "P/E NTM",
        "EV/EBITDA NTM",
        "Price To Book Value Per Share (Daily Time Series Ratio)",
    ]
    assert set(fields) <= set(pipeline_data)
    ratios = pipeline_data.loc[NON_FINANCIALS, fields]
    assert ratios.notna().all().all(), ratios
    assert ratios["EV/EBITDA NTM"].between(0, 200, inclusive="neither").all()


def test_financial_companies_exclude_debt_metrics(pipeline_data):
    fields = ["EV/EBITDA NTM", "Net Debt to EBITDA NTM", "Net Debt % of EV"]
    metrics = pipeline_data.loc[FINANCIALS, fields]
    assert metrics.isna().all().all(), metrics


@pytest.mark.parametrize("field", ["YTD Total Return", "1 Year Total Return"])
def test_returns_populated(pipeline_data, field):
    assert field in pipeline_data
    assert pipeline_data[field].isna().sum() <= 2
