"""FRED observation transport shared by the ECB and FOMC."""

import logging
import math
import os
from collections.abc import Callable
from datetime import date

import httpx

from lseg_toolkit.exceptions import DataRetrievalError

FRED_BASE_URL = "https://api.stlouisfed.org/fred"
_MISSING_KEY = "FRED_API_KEY environment variable not set"
logger = logging.getLogger(__name__)


def get_fred_api_key() -> str:
    key = os.environ.get("FRED_API_KEY")
    if not key or not key.strip():
        raise ValueError(_MISSING_KEY)
    return key


def fetch_history[H: (dict, list)](
    fetch: Callable[[str | None], H], api_key: str | None, allow_missing: bool
) -> H | None:
    try:
        history = fetch(api_key)
    except ValueError as exc:
        # Older callers also signal missing configuration with this ValueError.
        if not allow_missing or exc.args != (_MISSING_KEY,):
            raise
        logger.warning("FRED key unavailable, syncing without rate history")
        return None
    if not history and not allow_missing:
        raise DataRetrievalError("Empty FRED rate history")
    return history


def fetch_series(
    series: tuple[str, ...],
    api_key: str,
    start_date: date | None,
    end_date: date | None,
    *,
    base_url: str = FRED_BASE_URL,
    client_factory: Callable[..., httpx.Client] = httpx.Client,
) -> dict[str, dict[date, float]]:
    if not api_key.strip():
        raise ValueError(_MISSING_KEY)
    params = {"api_key": api_key, "file_type": "json", "sort_order": "asc"}
    if start_date:
        params["observation_start"] = start_date.isoformat()
    if end_date:
        params["observation_end"] = end_date.isoformat()

    # httpx logs full URLs at INFO, before response hooks run. Scope a distinct
    # filter to this call so overlapping requests don't restore logging early.
    def safe_record(record: logging.LogRecord) -> bool:
        return "api_key=" not in record.getMessage()

    http_logger = logging.getLogger("httpx")
    http_logger.addFilter(safe_record)
    result = {}
    try:
        with client_factory(timeout=30.0) as client:
            for name in series:
                response = client.get(
                    f"{base_url}/series/observations",
                    params={**params, "series_id": name},
                )
                response.raise_for_status()
                result[name] = _parse_observations(response)
    except httpx.HTTPStatusError as exc:
        raise DataRetrievalError(
            f"FRED request failed (HTTP {exc.response.status_code})"
        ) from None
    except httpx.HTTPError:
        raise DataRetrievalError("FRED request failed") from None
    finally:
        http_logger.removeFilter(safe_record)
    return result


def _parse_observations(response: httpx.Response) -> dict[date, float]:
    try:
        rows = response.json()["observations"]
        if not isinstance(rows, list):
            raise ValueError
        history = {}
        for row in rows:
            day = date.fromisoformat(row["date"])
            value = row["value"]
            if value in (".", ""):
                continue
            rate = float(value)
            if isinstance(value, bool) or not math.isfinite(rate):
                raise ValueError
            history[day] = rate
        return history
    except (KeyError, TypeError, ValueError, OverflowError):
        raise DataRetrievalError("Malformed FRED observations") from None
