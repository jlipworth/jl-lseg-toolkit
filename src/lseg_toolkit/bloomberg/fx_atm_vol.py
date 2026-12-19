"""
Supported Bloomberg FX ATM implied volatility workflow.
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date
from typing import TYPE_CHECKING

import pandas as pd

from .connection import BloombergSession
from .normalize import add_extraction_metadata, rank_rows, supported_values

if TYPE_CHECKING:
    from collections.abc import Sequence


DEFAULT_PAIRS = ["EURUSD", "USDJPY", "GBPUSD", "AUDUSD", "USDCHF", "USDCAD"]
DEFAULT_TENORS = ["1W", "1M", "2M", "3M", "6M", "9M", "1Y", "2Y"]
FX_ATM_VOL_FIELDS = ["PX_LAST", "NAME", "LAST_UPDATE"]
FX_ATM_VOL_SOURCE = "bloomberg"
FX_ATM_VOL_QUOTE_TYPE = "atm_vol"


_COMMON = ["source", "quote_type", "ticker"]
_SNAPSHOT = [
    "pair",
    "tenor",
    "atm_vol",
    "name",
    "last_update",
    *_COMMON,
    "extract_date",
    "_security_error",
]
_HISTORY = ["date", "pair", "tenor", "atm_vol", *_COMMON, "_security_error"]


def generate_fx_atm_vol_tickers(
    pairs: Sequence[str] | None = None,
    tenors: Sequence[str] | None = None,
) -> list[dict[str, str]]:
    """Generate supported Bloomberg FX ATM vol tickers."""
    normalized_pairs = supported_values(pairs, DEFAULT_PAIRS, "FX ATM vol", "pair")
    normalized_tenors = supported_values(tenors, DEFAULT_TENORS, "FX ATM vol", "tenor")

    return [
        {"ticker": f"{pair}V{tenor} BGN Curncy", "pair": pair, "tenor": tenor}
        for pair in normalized_pairs
        for tenor in normalized_tenors
    ]


def _normalize(
    df: pd.DataFrame, tickers: list[dict[str, str]], *, historical: bool
) -> pd.DataFrame:
    columns = _HISTORY if historical else _SNAPSHOT
    if df.empty:
        return df.reindex(columns=columns)
    result = df.rename(
        columns={
            "security": "ticker",
            "PX_LAST": "atm_vol",
            "NAME": "name",
            "LAST_UPDATE": "last_update",
        }
    )
    if not historical:
        result = add_extraction_metadata(result.dropna(subset=["atm_vol"]))
    for dimension in ("pair", "tenor"):
        result[dimension] = (
            result["ticker"]
            .map({item["ticker"]: item[dimension] for item in tickers})
            .fillna("")
        )
    result["source"] = FX_ATM_VOL_SOURCE
    result["quote_type"] = FX_ATM_VOL_QUOTE_TYPE
    return rank_rows(
        result.reindex(columns=columns), pair=DEFAULT_PAIRS, tenor=DEFAULT_TENORS
    )


def extract_fx_atm_vol_snapshot(
    pairs: Sequence[str] | None = None,
    tenors: Sequence[str] | None = None,
    *,
    session: BloombergSession | None = None,
) -> pd.DataFrame:
    """Fetch current FX ATM implied vol from Bloomberg."""
    tickers = generate_fx_atm_vol_tickers(pairs, tenors)
    with BloombergSession() if session is None else nullcontext(session) as client:
        frame = client.get_reference_data(
            [item["ticker"] for item in tickers], FX_ATM_VOL_FIELDS
        )
    return _normalize(frame, tickers, historical=False)


def extract_fx_atm_vol_historical(
    start_date: date,
    end_date: date | None = None,
    pairs: Sequence[str] | None = None,
    tenors: Sequence[str] | None = None,
    *,
    session: BloombergSession | None = None,
) -> pd.DataFrame:
    """Fetch historical FX ATM implied vol from Bloomberg."""
    tickers = generate_fx_atm_vol_tickers(pairs, tenors)
    with BloombergSession() if session is None else nullcontext(session) as client:
        frame = client.get_historical_data(
            [item["ticker"] for item in tickers],
            ["PX_LAST"],
            start_date=start_date,
            end_date=end_date,
        )
    return _normalize(frame, tickers, historical=True)
