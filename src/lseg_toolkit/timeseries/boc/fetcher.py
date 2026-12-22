"""BoC meeting/rate fetcher - announcement dates + Valet Target Overnight Rate."""

from __future__ import annotations

from collections.abc import Collection
from datetime import date, timedelta

import httpx

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries._meetings import history
from lseg_toolkit.timeseries.boc.calendar_scraper import (
    fetch_decision_dates,
    fetch_future_boc_meetings,
)
from lseg_toolkit.timeseries.boc.models import BoCMeeting

VALET_BASE_URL = "https://www.bankofcanada.ca/valet"
# V39079 = "Target for the overnight rate" — verified against the Valet API.
BOC_TARGET_RATE_SERIES = "V39079"
BOC_SOURCE = "boc_announcements+valet"


def fetch_target_rate_history(
    start_date: date | None = None,
    end_date: date | None = None,
) -> dict[date, float]:
    """Fetch Target Overnight Rate history from BoC Valet API.

    Valet endpoint:
        /valet/observations/{series}/json?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD
    Returns object with `observations` array; each entry has a `d` (date) and
    a series-keyed value object like `{"v": "4.50"}`.
    """
    params: dict = {}
    if start_date:
        params["start_date"] = start_date.isoformat()
    if end_date:
        params["end_date"] = end_date.isoformat()

    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.get(
                f"{VALET_BASE_URL}/observations/{BOC_TARGET_RATE_SERIES}/json",
                params=params,
            )
            resp.raise_for_status()
            rows = resp.json()["observations"]
        if not isinstance(rows, list):
            raise ValueError
        rates = {}
        for row in rows:
            value = row[BOC_TARGET_RATE_SERIES]["v"]
            if value in ("", ".", None):
                continue
            rates[date.fromisoformat(row["d"])] = history.parse_rate(value)
        return rates
    except httpx.HTTPError as exc:
        raise DataRetrievalError("BoC Valet request failed") from exc
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise DataRetrievalError("Malformed BoC Valet observations") from exc


def build_boc_meetings_from_dates(
    dates: list[date],
    rate_history: dict[date, float] | None = None,
) -> list[BoCMeeting]:
    return history.build_history(
        dates,
        rate_history,
        lambda day: BoCMeeting(meeting_date=day, source=BOC_SOURCE),
        # Since 2021 a new rate applies from the day after its announcement.
        effective_lag=timedelta(days=1),
    )


def fetch_boc_meetings(
    allow_missing_rate_history: bool = True,
    known_dates: Collection[date] = (),
) -> list[BoCMeeting]:
    """Fetch past BoC decisions with their rate, and the scheduled meetings.

    Pass the announcement dates already stored to skip the archive.
    """
    rates = history.fetch_bank_history(
        fetch_target_rate_history, allow_missing_rate_history
    )
    return history.with_schedule(
        build_boc_meetings_from_dates(fetch_decision_dates(known_dates), rates),
        fetch_future_boc_meetings,
    )
