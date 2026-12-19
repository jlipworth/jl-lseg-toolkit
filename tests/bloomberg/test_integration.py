import os
from importlib.util import find_spec

import pytest

from lseg_toolkit.bloomberg.fx_atm_vol import extract_fx_atm_vol_snapshot
from lseg_toolkit.bloomberg.jgb import extract_jgb_snapshot

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("RUN_BLOOMBERG_INTEGRATION") != "1",
        reason="Set RUN_BLOOMBERG_INTEGRATION=1 to run Bloomberg Desktop API tests.",
    ),
    pytest.mark.skipif(find_spec("blpapi") is None, reason="blpapi is not installed."),
]


def test_jgb_snapshot_smoke():
    df = extract_jgb_snapshot(["10Y"])
    assert not df.empty
    assert {"tenor", "ticker"}.issubset(df.columns)


def test_fx_atm_vol_snapshot_smoke():
    df = extract_fx_atm_vol_snapshot(pairs=["EURUSD"], tenors=["1M"])
    assert not df.empty
    assert {"pair", "tenor", "ticker"}.issubset(df.columns)
