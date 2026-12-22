"""ECB meeting/rate fetcher - combines announcement dates and FRED ECBDFR."""

from __future__ import annotations

from collections.abc import Collection
from datetime import date, timedelta

from lseg_toolkit.timeseries._meetings import fred, history
from lseg_toolkit.timeseries._meetings.fred import get_fred_api_key
from lseg_toolkit.timeseries.ecb.calendar_scraper import (
    fetch_decision_dates,
    fetch_future_ecb_meetings,
)
from lseg_toolkit.timeseries.ecb.models import ECBMeeting

FRED_DFR_SERIES = "ECBDFR"
ECB_SOURCE = "ecb_decisions+fred"


def fetch_dfr_history(
    api_key: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> dict[date, float]:
    """Fetch Deposit Facility Rate history from FRED (series ECBDFR)."""
    series = fred.fetch_series(
        (FRED_DFR_SERIES,),
        get_fred_api_key() if api_key is None else api_key,
        start_date,
        end_date,
    )
    return series[FRED_DFR_SERIES]


def build_ecb_meetings_from_dates(
    dates: list[date],
    rate_history: dict[date, float] | None = None,
) -> list[ECBMeeting]:
    """Build ECBMeeting records from announcement dates + DFR history."""
    return history.build_history(
        dates,
        rate_history,
        lambda day: ECBMeeting(meeting_date=day, source=ECB_SOURCE),
        # A new rate applies from the next main refinancing operation.
        effective_lag=timedelta(days=7),
    )


def fetch_ecb_meetings(
    api_key: str | None = None,
    allow_missing_rate_history: bool = True,
    known_dates: Collection[date] = (),
) -> list[ECBMeeting]:
    """Fetch past ECB decisions with their DFR, and the scheduled meetings.

    Pass the announcement dates already stored to skip the pages of their years.
    """
    rates = fred.fetch_history(fetch_dfr_history, api_key, allow_missing_rate_history)
    return history.with_schedule(
        build_ecb_meetings_from_dates(fetch_decision_dates(known_dates), rates),
        fetch_future_ecb_meetings,
    )
