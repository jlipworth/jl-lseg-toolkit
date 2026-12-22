"""Build decisions from dated observations and merge them with schedules."""

import logging
from bisect import bisect_left
from collections.abc import Callable, Mapping
from datetime import date, timedelta
from math import isfinite

import httpx

from lseg_toolkit.exceptions import DataRetrievalError

from .models import BaseMeeting, RateDecision

logger = logging.getLogger(__name__)
# Allow publication delays over weekends and holidays.
_MAX_DELAY = timedelta(days=7)


def parse_rate(value: str | float) -> float:
    """Reject boolean and non-finite observations from rate providers."""
    rate = float(value)
    if isinstance(value, bool) or not isfinite(rate):
        raise ValueError("Invalid policy rate")
    return rate


def derive_decision_dates(rate_history: dict[date, float]) -> list[date]:
    """Keep the first observation and subsequent changes in the daily series."""
    days = sorted(rate_history)
    return [
        day
        for i, day in enumerate(days)
        if i == 0 or rate_history[day] != rate_history[days[i - 1]]
    ]


def rate_change(
    previous: float | None, current: float | None
) -> tuple[int | None, RateDecision | None]:
    if previous is None or current is None:
        return None, None
    bps = round((current - previous) * 100)
    if bps > 0:
        return bps, RateDecision.HIKE
    if bps < 0:
        return bps, RateDecision.CUT
    return 0, RateDecision.HOLD


def build_history[M: BaseMeeting](
    dates: list[date],
    rates: Mapping[date, float | tuple[float, float]] | None,
    make_meeting: Callable[[date], M],
    *,
    effective_lag: timedelta = timedelta(0),
) -> list[M]:
    """Align single rates or (upper, lower) pairs without crossing a meeting.

    ``effective_lag`` is how long after the announcement the source first shows
    the new rate. Observations before then still carry the previous one.
    """
    days = sorted(set(dates))
    observations = sorted(rates) if rates else []
    meetings = []
    previous = None
    for i, day in enumerate(days):
        meeting = make_meeting(day)
        index = bisect_left(observations, day + effective_lag)
        if rates and index < len(observations):
            observed = observations[index]
            if observed - day <= _MAX_DELAY and (
                i + 1 == len(days) or observed < days[i + 1]
            ):
                value = rates[observed]
                upper, lower = value if isinstance(value, tuple) else (value, value)
                meeting.rate_upper = upper
                meeting.rate_lower = lower
                meeting.rate_change_bps, meeting.decision = rate_change(previous, upper)
        # An unresolved meeting breaks the chain of known decisions.
        previous = meeting.rate_upper
        meetings.append(meeting)
    return meetings


def merge_meetings[M: BaseMeeting](historical: list[M], scheduled: list[M]) -> list[M]:
    combined = {m.meeting_date: m for m in historical}
    for meeting in scheduled:
        combined.setdefault(meeting.meeting_date, meeting)
    return [combined[d] for d in sorted(combined)]


def with_schedule[M: BaseMeeting](
    historical: list[M], fetch: Callable[[], list[M]]
) -> list[M]:
    try:
        scheduled = fetch()
    except (DataRetrievalError, httpx.HTTPError, ValueError):
        logger.warning("Failed to fetch scheduled meetings", exc_info=True)
        scheduled = []
    return merge_meetings(historical, scheduled)


def fetch_bank_history(
    fetch: Callable[[], dict[date, float]], allow_missing: bool
) -> dict[date, float]:
    """Apply the direct BoC/BoE providers' optional outage fallback."""
    try:
        history = fetch()
    except (httpx.HTTPError, DataRetrievalError, ValueError):
        if not allow_missing:
            raise
        logger.warning("Bank rate history unavailable", exc_info=True)
        return {}
    if not history and not allow_missing:
        raise DataRetrievalError("Empty rate history")
    return history


def fetch_rate_derived_meetings[M: BaseMeeting](
    rates: dict[date, float] | None,
    build: Callable[[list[date], dict[date, float] | None], list[M]],
    fetch_schedule: Callable[[], list[M]],
) -> list[M]:
    """Combine observed changes in a single rate with upcoming meetings."""
    dates = derive_decision_dates(rates) if rates else []
    return with_schedule(build(dates, rates), fetch_schedule)
