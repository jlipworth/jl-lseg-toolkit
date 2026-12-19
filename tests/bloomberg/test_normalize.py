from datetime import date

from lseg_toolkit.bloomberg.normalize import (
    add_extraction_metadata,
    normalize_historical_rows,
    normalize_reference_rows,
)


def test_normalize_reference_rows_preserves_security_and_fields():
    df = normalize_reference_rows(
        [
            {"security": "GJGB10 Index", "PX_LAST": 2.19, "NAME": "JGB 10Y"},
        ],
        ["PX_LAST", "NAME"],
    )

    assert list(df.columns) == ["security", "PX_LAST", "NAME", "_security_error"]
    assert df.loc[0, "security"] == "GJGB10 Index"
    assert df.loc[0, "PX_LAST"] == 2.19


def test_normalize_historical_rows_sorts_by_date_then_security():
    df = normalize_historical_rows(
        [
            {"date": date(2026, 1, 2), "security": "B", "PX_LAST": 2.0},
            {"date": date(2026, 1, 1), "security": "A", "PX_LAST": 1.0},
        ],
        ["PX_LAST"],
    )

    assert list(df["security"]) == ["A", "B"]


def test_add_extraction_metadata_adds_iso_date():
    df = add_extraction_metadata(
        normalize_reference_rows(
            [{"security": "GJGB2 Index", "PX_LAST": 1.2}],
            ["PX_LAST"],
        ),
        extraction_date=date(2026, 3, 24),
    )

    assert df.loc[0, "extract_date"] == "2026-03-24"


def test_empty_schemas_with_caller_owned_session():
    from unittest.mock import MagicMock

    import pandas as pd

    from lseg_toolkit.bloomberg import fx_atm_vol, jgb

    session = MagicMock()
    session.get_reference_data.return_value = pd.DataFrame()
    session.get_historical_data.return_value = pd.DataFrame()
    assert list(normalize_reference_rows([], ["PX_LAST"])) == [
        "security",
        "PX_LAST",
        "_security_error",
    ]
    for snapshot, history, keys, metadata in [
        (
            jgb.extract_jgb_snapshot,
            jgb.extract_jgb_historical,
            ["tenor", "yield"],
            ["currency", "instrument", "source", "ticker"],
        ),
        (
            fx_atm_vol.extract_fx_atm_vol_snapshot,
            fx_atm_vol.extract_fx_atm_vol_historical,
            ["pair", "tenor", "atm_vol"],
            ["source", "quote_type", "ticker"],
        ),
    ]:
        assert list(snapshot(session=session)) == [
            *keys,
            "name",
            "last_update",
            *metadata,
            "extract_date",
            "_security_error",
        ]
        assert list(history(date(2025, 1, 1), session=session)) == [
            "date",
            *keys,
            *metadata,
            "_security_error",
        ]
    session.__enter__.assert_not_called()
    session.__exit__.assert_not_called()
    session.disconnect.assert_not_called()


def test_empty_filtered_snapshot_preserves_provider_diagnostics():
    from unittest.mock import MagicMock

    import pandas as pd

    from lseg_toolkit.bloomberg import extract_fx_atm_vol_snapshot

    session = MagicMock()
    raw = pd.DataFrame({"security": ["EURUSDV1W BGN Curncy"], "PX_LAST": [None]})
    raw.attrs["security_errors"] = {"EURUSDV1W BGN Curncy": "denied"}
    session.get_reference_data.return_value = raw
    result = extract_fx_atm_vol_snapshot(session=session)
    assert result.empty and "atm_vol" in result
    assert result.attrs == raw.attrs
