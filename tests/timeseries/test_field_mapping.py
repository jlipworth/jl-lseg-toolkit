from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from lseg_toolkit.timeseries.storage.field_mapping import FieldMapper


class TestFieldMapper:
    @pytest.mark.parametrize(
        "shape,raw,expected",
        [
            (
                "ohlcv",
                {
                    "SETTLE": 99.25,
                    "ACVOL_UNS": 1234,
                    "OPINT_1": 456,
                    "session_date": date(2026, 3, 2),
                },
                {
                    "close": 99.25,
                    "settle": 99.25,
                    "volume": 1234,
                    "open_interest": 456,
                    "session_date": date(2026, 3, 2),
                },
            ),
            (
                "quote",
                {
                    "BID": 1.085,
                    "ASK": 1.0852,
                    "BID_HIGH_1": 1.086,
                    "BID_LOW_1": 1.084,
                    "OPEN_BID": 1.0845,
                },
                {
                    "bid": 1.085,
                    "ask": 1.0852,
                    "bid_high": 1.086,
                    "bid_low": 1.084,
                    "open_bid": 1.0845,
                },
            ),
            (
                "rate",
                {
                    "PRIMACT_1": 4.11,
                    "BID": 4.1,
                    "ASK": 4.12,
                    "BID_HIGH_1": 4.15,
                    "BID_LOW_1": 4.05,
                },
                {
                    "rate": 4.11,
                    "bid": 4.1,
                    "ask": 4.12,
                    "high_rate": 4.15,
                    "low_rate": 4.05,
                },
            ),
            (
                "bond",
                {
                    "MID_YLD_1": 4.25,
                    "B_YLD_1": 4.24,
                    "A_YLD_1": 4.26,
                    "OPEN_PRC": 99.5,
                    "MOD_DURTN": 8.7,
                    "BPV": 0.081,
                },
                {
                    "yield": 4.25,
                    "yield_bid": 4.24,
                    "yield_ask": 4.26,
                    "open_price": 99.5,
                    "mod_duration": 8.7,
                    "dv01": 0.081,
                },
            ),
        ],
    )
    def test_extract_row(self, shape, raw, expected):
        extracted = FieldMapper.extract_row(pd.Series(raw), shape)
        assert {key: extracted[key] for key in expected} == expected

    def test_extract_required_field_raises(self):
        row = pd.Series({"volume": 1000})

        with pytest.raises(ValueError, match="Required field 'close'"):
            FieldMapper.extract_row(row, "ohlcv")

    def test_calculate_mid(self):
        assert FieldMapper.calculate_mid(100.0, 100.5) == 100.25
        assert FieldMapper.calculate_mid(None, 100.5) is None


def test_rate_aliases_coalesce_by_priority_including_duplicate_labels():
    from lseg_toolkit.timeseries.enums import DataShape

    df = pd.DataFrame(
        [[1, 2, 3, 4], [5, 6, None, None], [7, None, None, None], [8, 9, None, 10]],
        columns=["HST_CLOSE", "PRIMACT_1", "rate", "rate"],
    )
    actual = FieldMapper.normalize_frame(df, DataShape.RATE)
    assert actual.columns.tolist() == ["rate"]
    assert actual.rate.tolist() == [3, 6, 7, 10]
    assert df.shape == (4, 4)


@pytest.mark.parametrize(
    "shape,target,raw,normalized",
    [
        ("rate", "rate", ("BID", "ASK"), ("bid", "ask")),
        ("rate", "open_rate", ("OPEN_BID", "OPEN_ASK"), ("open_bid", "open_ask")),
        ("bond", "yield", ("B_YLD_1", "A_YLD_1"), ("yield_bid", "yield_ask")),
    ],
)
def test_vectorized_midpoint_precedes_bid_and_preserves_zero(
    shape, target, raw, normalized
):
    for bid, ask in (raw, normalized):
        frame = pd.DataFrame(
            {
                bid: [0, 0, 2],
                ask: [3, 4, None],
                target: pd.array([pd.NA, 0, pd.NA], dtype="Int64"),
            }
        )
        assert FieldMapper.normalize_frame(frame, shape)[target].tolist() == [1.5, 0, 2]


def test_bond_yield_fallback_before_validation_and_dirty_price():
    row = FieldMapper.extract_row(
        pd.Series(
            {
                "B_YLD_1": 2,
                "A_YLD_1": 4,
                "SEC_YLD_1": 8,
                "CLEAN_PRC": 97,
                "ACCR_INT": 1.25,
            }
        ),
        "bond",
    )
    assert row["yield"] == 3
    assert row["dirty_price"] == 98.25


def test_single_ric_columns_flatten_without_combining_instruments():
    from lseg_toolkit.exceptions import DataRetrievalError
    from lseg_toolkit.timeseries.enums import DataShape

    frame = pd.DataFrame({("ESc1", "TRDPRC_1"): [5000.0]})
    assert FieldMapper.normalize_frame(frame, DataShape.OHLCV).close.tolist() == [
        5000.0
    ]
    with pytest.raises(DataRetrievalError):
        FieldMapper.provider_frame(frame, DataShape.OHLCV, "NQc1")
    frame["NQc1", "TRDPRC_1"] = 100.0
    with pytest.raises(DataRetrievalError):
        FieldMapper.normalize_frame(frame, DataShape.OHLCV)


def test_bond_and_midpoint_numeric_coercion_and_fallbacks():
    from lseg_toolkit.timeseries.enums import DataShape

    # Non-numeric primary yield falls back to bid/ask midpoint
    df = pd.DataFrame({"MID_YLD_1": ["N/A"], "B_YLD_1": [4.0], "A_YLD_1": [6.0]})
    out = FieldMapper.normalize_frame(df, DataShape.BOND)
    assert out["yield"].iat[0] == pytest.approx(5.0)
    assert pd.api.types.is_numeric_dtype(out["yield"])

    # Numeric strings coerce to numeric across BOND, QUOTE, and RATE
    bond_str = FieldMapper.normalize_frame(
        pd.DataFrame({"MID_YLD_1": ["4.0"]}), DataShape.BOND
    )
    assert bond_str["yield"].iat[0] == pytest.approx(4.0)
    assert pd.api.types.is_numeric_dtype(bond_str["yield"])

    fx_str = FieldMapper.normalize_frame(
        pd.DataFrame({"MID_PRICE": ["1.25"]}), DataShape.QUOTE
    )
    assert fx_str["mid"].iat[0] == pytest.approx(1.25)
    assert pd.api.types.is_numeric_dtype(fx_str["mid"])

    rate_str = FieldMapper.normalize_frame(
        pd.DataFrame({"PRIMACT_1": ["4.50"]}), DataShape.RATE
    )
    assert rate_str["rate"].iat[0] == pytest.approx(4.5)
    assert pd.api.types.is_numeric_dtype(rate_str["rate"])

    # Invalid bid does not raise ValueError and falls back to SEC_YLD_1
    bad_bid = pd.DataFrame({"B_YLD_1": ["bad"], "A_YLD_1": [6.0], "SEC_YLD_1": ["4.2"]})
    out_sec = FieldMapper.normalize_frame(bad_bid, DataShape.BOND)
    assert out_sec["yield"].iat[0] == pytest.approx(4.2)


def test_custom_mapping_does_not_overwrite_with_explicitly_remapped_source():
    df = pd.DataFrame({"TRDPRC_1": [4.0], "CLOSE": [6.0]})
    out = FieldMapper.normalize_frame(df, {"TRDPRC_1": "close", "CLOSE": "prior_close"})
    assert out["close"].iat[0] == pytest.approx(4.0)
    assert out["prior_close"].iat[0] == pytest.approx(6.0)
