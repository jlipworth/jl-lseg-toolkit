"""Request intraday bars from LSEG's historical-pricing endpoint.

``rd.get_history`` calls the same endpoint, but parses each timestamp on its own
(about 0.1 ms per row), pages through a window one request at a time, and fails a
whole batch when one RIC is unknown. One call here is one HTTP request.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import pandas as pd
from lseg.data.delivery import endpoint_request

from lseg_toolkit.exceptions import DataRetrievalError, ProviderUnavailableError

logger = logging.getLogger(__name__)

URL = "/data/historical-pricing/v1/views/intraday-summaries/{ric}"
INTERVALS = {
    "1min": "PT1M",
    "5min": "PT5M",
    "10min": "PT10M",
    "30min": "PT30M",
    "hourly": "PT1H",
}
# Statuses that repeating the same request cannot change.
_REJECTED = {400, 403, 404}


def supports(rics: list[str], fields: list[str] | None, interval: str) -> bool:
    """Custom instruments and TR fields come from other endpoints."""
    return (
        interval in INTERVALS
        and not any(ric.startswith("S)") for ric in rics)
        and not any(field.upper().startswith("TR.") for field in fields or [])
    )


def request_bars(
    ric: str, start: str, end: str, interval: str, fields: list[str] | None = None
) -> pd.DataFrame:
    """Fetch one page of bars, oldest first, with timezone-naive UTC timestamps.

    Raises:
        DataRetrievalError: If LSEG rejects the request, e.g. for an unknown RIC.
        ProviderUnavailableError: If the same request may succeed later.
    """
    names = [field.upper() for field in fields or []]
    query = {"start": _utc(start), "end": _utc(end), "interval": INTERVALS[interval]}
    if names:
        query["fields"] = ",".join(dict.fromkeys([*names, "DATE_TIME"]))
    response = endpoint_request.Definition(
        url=URL, path_parameters={"ric": ric}, query_parameters=query
    ).get_data()
    return _to_frame(_page(ric, response), names)


def _utc(value: str) -> str:
    """Write a bound the way the endpoint accepts it; naive times are UTC."""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC).replace(tzinfo=None)
    return f"{moment.isoformat()}Z"


def _page(ric: str, response: Any) -> dict[str, Any]:
    """Return the response body, telling a rejected request from an empty one."""
    if not response.is_success:
        status = getattr(response.raw, "status_code", None)
        detail = "; ".join(f"{e.message} ({e.code})" for e in response.errors)
        kind = DataRetrievalError if status in _REJECTED else ProviderUnavailableError
        raise kind(f"{ric}: {detail or f'HTTP {status}'}")
    page = response.data.raw
    if isinstance(page, list):
        page = page[0] if page else None
    if not isinstance(page, dict):
        raise ProviderUnavailableError(f"{ric}: response has no content")
    # An unknown RIC or missing permission arrives as HTTP 200 with a status.
    if problem := page.get("status"):
        code = str(problem.get("code", ""))
        detail = f"{ric}: {problem.get('message', 'no message')} ({code})"
        if "headers" not in page:
            raise (DataRetrievalError if ".User" in code else ProviderUnavailableError)(
                detail
            )
        logger.warning("%s", detail)
    return page


def _to_frame(page: dict[str, Any], names: list[str]) -> pd.DataFrame:
    if not page.get("data"):
        return pd.DataFrame()
    headers = {header["name"]: header["type"] for header in page["headers"]}
    frame = pd.DataFrame(page["data"], columns=list(headers))
    index = pd.to_datetime(frame.pop("DATE_TIME"), format="ISO8601", utc=True)
    frame.index = pd.DatetimeIndex(index, name="Timestamp").tz_localize(None)
    numeric = [name for name, kind in headers.items() if kind == "number"]
    frame[numeric] = frame[numeric].apply(pd.to_numeric)
    if names:
        frame = frame[
            sorted(
                headers.keys() - {"DATE_TIME"}, key=lambda name: names.index(str(name))
            )
        ]
    return frame.sort_index()
