"""ECB meeting/rate fetcher - combines calendar dates and FRED ECBDFR."""

from __future__ import annotations

from datetime import date

from lseg_toolkit.timeseries._meetings import fred, history
from lseg_toolkit.timeseries._meetings.fred import get_fred_api_key
from lseg_toolkit.timeseries.ecb.calendar_scraper import fetch_future_ecb_meetings
from lseg_toolkit.timeseries.ecb.models import ECBMeeting

FRED_DFR_SERIES = "ECBDFR"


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
        lambda day: ECBMeeting(meeting_date=day, source="fred+ecb_calendar"),
    )


def fetch_ecb_meetings(
    api_key: str | None = None,
    allow_missing_rate_history: bool = True,
) -> list[ECBMeeting]:
    """Fetch ECB monetary-policy meetings: future from calendar, history from DFR."""
    rates = fred.fetch_history(fetch_dfr_history, api_key, allow_missing_rate_history)
    return history.fetch_rate_derived_meetings(
        rates, build_ecb_meetings_from_dates, fetch_future_ecb_meetings
    )
