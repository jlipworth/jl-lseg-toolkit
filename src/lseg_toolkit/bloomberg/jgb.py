"""
Supported Bloomberg JGB yields workflow.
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


JGB_TICKERS = {
    "1Y": "GJGB1 Index",
    "2Y": "GJGB2 Index",
    "3Y": "GJGB3 Index",
    "4Y": "GJGB4 Index",
    "5Y": "GJGB5 Index",
    "6Y": "GJGB6 Index",
    "7Y": "GJGB7 Index",
    "8Y": "GJGB8 Index",
    "9Y": "GJGB9 Index",
    "10Y": "GJGB10 Index",
    "15Y": "GJGB15 Index",
    "20Y": "GJGB20 Index",
    "25Y": "GJGB25 Index",
    "30Y": "GJGB30 Index",
    "40Y": "GJGB40 Index",
}
JGB_FIELDS = ["PX_LAST", "NAME", "LAST_UPDATE"]
JGB_TENOR_ORDER = list(JGB_TICKERS)
JGB_CURRENCY = "JPY"
JGB_INSTRUMENT = "jgb_yield"
JGB_SOURCE = "bloomberg"


_COMMON = ["currency", "instrument", "source", "ticker"]
_SNAPSHOT = [
    "tenor",
    "yield",
    "name",
    "last_update",
    *_COMMON,
    "extract_date",
    "_security_error",
]
_HISTORY = ["date", "tenor", "yield", *_COMMON, "_security_error"]


def get_jgb_tickers(tenors: Sequence[str] | None = None) -> dict[str, str]:
    """Return the configured JGB tickers for the requested tenors."""
    requested = supported_values(tenors, JGB_TENOR_ORDER, "JGB", "tenor")
    return {tenor: JGB_TICKERS[tenor] for tenor in requested}


def _normalize(
    df: pd.DataFrame, tickers: dict[str, str], *, historical: bool
) -> pd.DataFrame:
    columns = _HISTORY if historical else _SNAPSHOT
    if df.empty:
        return df.reindex(columns=columns)
    result = df.rename(
        columns={
            "security": "ticker",
            "PX_LAST": "yield",
            "NAME": "name",
            "LAST_UPDATE": "last_update",
        }
    )
    result["tenor"] = result["ticker"].map(
        {ticker: tenor for tenor, ticker in tickers.items()}
    )
    result["currency"] = JGB_CURRENCY
    result["instrument"] = JGB_INSTRUMENT
    result["source"] = JGB_SOURCE
    if not historical:
        result = add_extraction_metadata(result)
    return rank_rows(result.reindex(columns=columns), tenor=JGB_TENOR_ORDER)


def extract_jgb_snapshot(
    tenors: Sequence[str] | None = None, *, session: BloombergSession | None = None
) -> pd.DataFrame:
    """Fetch current JGB yields from Bloomberg."""
    tickers = get_jgb_tickers(tenors)
    with BloombergSession() if session is None else nullcontext(session) as client:
        frame = client.get_reference_data(list(tickers.values()), JGB_FIELDS)
    return _normalize(frame, tickers, historical=False)


def extract_jgb_historical(
    start_date: date,
    end_date: date | None = None,
    tenors: Sequence[str] | None = None,
    *,
    session: BloombergSession | None = None,
) -> pd.DataFrame:
    """Fetch historical JGB yields from Bloomberg."""
    tickers = get_jgb_tickers(tenors)
    with BloombergSession() if session is None else nullcontext(session) as client:
        frame = client.get_historical_data(
            list(tickers.values()),
            ["PX_LAST"],
            start_date=start_date,
            end_date=end_date,
        )
    return _normalize(frame, tickers, historical=True)
