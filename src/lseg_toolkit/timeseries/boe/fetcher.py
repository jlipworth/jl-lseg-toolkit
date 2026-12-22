"""BoE meeting/rate fetcher.

Combines BoE-published Bank Rate history (Interactive Database series IUDBEDR,
daily) with the MPC voting record and upcoming-meeting calendar.

FRED's BOERUKM series was discontinued at 2017-01-01, so we go directly to
``bankofengland.co.uk/boeapps/database`` for the rate history.
"""

from __future__ import annotations

from datetime import date

from lseg_toolkit.timeseries._meetings import history
from lseg_toolkit.timeseries.boe.bank_rate_scraper import fetch_boe_bank_rate_history
from lseg_toolkit.timeseries.boe.calendar_scraper import (
    fetch_decision_dates,
    fetch_future_boe_meetings,
)
from lseg_toolkit.timeseries.boe.models import BoEMeeting

BOE_SOURCE = "boe_iadb+boe_calendar"


def build_boe_meetings_from_dates(
    dates: list[date],
    rate_history: dict[date, float] | None = None,
) -> list[BoEMeeting]:
    return history.build_history(
        dates,
        rate_history,
        lambda day: BoEMeeting(meeting_date=day, source=BOE_SOURCE),
    )


def fetch_boe_meetings(
    api_key: str | None = None,  # noqa: ARG001 — kept for sync_boe_meetings signature compat
    allow_missing_rate_history: bool = True,
) -> list[BoEMeeting]:
    """Fetch past MPC decisions with their rate, and the scheduled meetings.

    Rate changes before the first MPC meeting are included as well.
    """
    dates = fetch_decision_dates()
    rates = history.fetch_bank_history(
        fetch_boe_bank_rate_history, allow_missing_rate_history
    )
    changes = history.derive_decision_dates(rates)[1:]
    earlier = [day for day in changes if day < dates[0]]
    return history.with_schedule(
        build_boe_meetings_from_dates(earlier + dates, rates),
        fetch_future_boe_meetings,
    )
