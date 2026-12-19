"""Pydantic models for Bank of Canada rate-decision meetings (FAD)."""

from lseg_toolkit.timeseries._meetings.models import BaseMeeting
from lseg_toolkit.timeseries._meetings.models import RateDecision as RateDecision


class BoCMeeting(BaseMeeting):
    """Bank of Canada Fixed Announcement Date (FAD) record.

    rate_upper == rate_lower == Target Overnight Rate (single policy rate).
    """

    source: str = "boc_calendar"
