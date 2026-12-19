"""BoE meeting/rate fetcher.

Combines BoE-published Bank Rate history (Interactive Database series IUDBEDR,
daily) with the BoE MPC upcoming-meeting calendar.

FRED's BOERUKM series was discontinued at 2017-01-01, so we go directly to
``bankofengland.co.uk/boeapps/database`` for the rate history.
"""

from __future__ import annotations

from datetime import date

from lseg_toolkit.timeseries._meetings import history
from lseg_toolkit.timeseries.boe.bank_rate_scraper import (
    derive_decision_dates,
    fetch_boe_bank_rate_history,
)
from lseg_toolkit.timeseries.boe.calendar_scraper import fetch_future_boe_meetings
from lseg_toolkit.timeseries.boe.models import BoEMeeting
from lseg_toolkit.timeseries.boe.models import RateDecision as RateDecision


def build_boe_meetings_from_dates(
    dates: list[date],
    rate_history: dict[date, float] | None = None,
) -> list[BoEMeeting]:
    return history.build_history(
        dates,
        rate_history,
        lambda day: BoEMeeting(meeting_date=day, source="boe_iadb+boe_calendar"),
    )


def fetch_boe_meetings(
    api_key: str | None = None,  # noqa: ARG001 — kept for sync_boe_meetings signature compat
    allow_missing_rate_history: bool = True,
) -> list[BoEMeeting]:
    rates = history.fetch_bank_history(
        fetch_boe_bank_rate_history, allow_missing_rate_history
    )
    dates = derive_decision_dates(rates) if rates else []
    historical = build_boe_meetings_from_dates(dates, rates)
    return history.with_schedule(historical, fetch_future_boe_meetings)
