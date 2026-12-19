from datetime import date

import pandas as pd
import pytest

from lseg_toolkit.bloomberg import fx_atm_vol as fx_module
from lseg_toolkit.exceptions import ConfigurationError


@pytest.mark.parametrize(("pair", "tenor"), [("EURUSD", "1M"), ("eurusd", "1m")])
def test_generate_fx_atm_vol_tickers_uses_validated_pattern(pair, tenor):
    tickers = fx_module.generate_fx_atm_vol_tickers([pair], [tenor])

    assert tickers == [
        {
            "ticker": "EURUSDV1M BGN Curncy",
            "pair": "EURUSD",
            "tenor": "1M",
        }
    ]


def test_generate_fx_atm_vol_tickers_builds_grid():
    tickers = fx_module.generate_fx_atm_vol_tickers(["EURUSD", "USDJPY"], ["1M", "3M"])
    assert len(tickers) == 4


@pytest.mark.parametrize(("pair", "tenor"), [("EURGBP", "1M"), ("EURUSD", "18M")])
def test_generate_fx_atm_vol_tickers_rejects_unknown_inputs(pair, tenor):
    with pytest.raises(ConfigurationError):
        fx_module.generate_fx_atm_vol_tickers([pair], [tenor])


def test_extract_fx_atm_vol_snapshot_normalizes_supported_schema(bloomberg_session):
    snapshot_df = pd.DataFrame(
        [
            {
                "security": "USDJPYV1M BGN Curncy",
                "PX_LAST": 8.4,
                "NAME": "USD-JPY OPT VOL 1M",
                "LAST_UPDATE": "2026-03-24T10:00:00",
                "_security_error": None,
            },
            {
                "security": "EURUSDV1M BGN Curncy",
                "PX_LAST": 4.99,
                "NAME": "EUR-USD OPT VOL 1M",
                "LAST_UPDATE": "2026-03-24T10:00:00",
                "_security_error": None,
            },
            {
                "security": "EURUSDV3M BGN Curncy",
                "PX_LAST": None,
                "NAME": "EUR-USD OPT VOL 3M",
                "LAST_UPDATE": "2026-03-24T10:00:00",
                "_security_error": "no value",
            },
        ]
    )

    bloomberg_session.get_reference_data.return_value = snapshot_df

    result = fx_module.extract_fx_atm_vol_snapshot(
        pairs=["USDJPY", "EURUSD"],
        tenors=["1M", "3M"],
    )

    bloomberg_session.get_reference_data.assert_called_once_with(
        [
            "USDJPYV1M BGN Curncy",
            "USDJPYV3M BGN Curncy",
            "EURUSDV1M BGN Curncy",
            "EURUSDV3M BGN Curncy",
        ],
        fx_module.FX_ATM_VOL_FIELDS,
    )
    assert list(result.columns) == [
        "pair",
        "tenor",
        "atm_vol",
        "name",
        "last_update",
        "source",
        "quote_type",
        "ticker",
        "extract_date",
        "_security_error",
    ]
    assert list(result["pair"]) == ["EURUSD", "USDJPY"]
    assert list(result["tenor"]) == ["1M", "1M"]
    assert list(result["atm_vol"]) == [4.99, 8.4]
    assert set(result["source"]) == {"bloomberg"}
    assert set(result["quote_type"]) == {"atm_vol"}


def test_extract_fx_atm_vol_historical_normalizes_supported_schema(bloomberg_session):
    historical_df = pd.DataFrame(
        [
            {
                "date": date(2026, 3, 24),
                "security": "USDJPYV1M BGN Curncy",
                "PX_LAST": 8.4,
                "_security_error": None,
            },
            {
                "date": date(2026, 3, 24),
                "security": "EURUSDV1M BGN Curncy",
                "PX_LAST": 4.99,
                "_security_error": None,
            },
        ]
    )

    bloomberg_session.get_historical_data.return_value = historical_df

    result = fx_module.extract_fx_atm_vol_historical(
        start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 24),
        pairs=["USDJPY", "EURUSD"],
        tenors=["1M"],
    )

    bloomberg_session.get_historical_data.assert_called_once_with(
        ["USDJPYV1M BGN Curncy", "EURUSDV1M BGN Curncy"],
        ["PX_LAST"],
        start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 24),
    )
    assert list(result.columns) == [
        "date",
        "pair",
        "tenor",
        "atm_vol",
        "source",
        "quote_type",
        "ticker",
        "_security_error",
    ]
    assert list(result["pair"]) == ["EURUSD", "USDJPY"]
    assert list(result["atm_vol"]) == [4.99, 8.4]
