"""Pydantic models for Bank of Canada rate-decision meetings (FAD)."""

from datetime import date

from pydantic import Field

from lseg_toolkit.timeseries._meetings.models import BaseMeeting
from lseg_toolkit.timeseries._meetings.models import RateDecision as RateDecision


class BoCMeeting(BaseMeeting):
    """Bank of Canada Fixed Announcement Date (FAD) record.

    rate_upper == rate_lower == Target Overnight Rate (single policy rate).
    """

    meeting_date: date = Field(..., description="FAD announcement date")
    rate_upper: float | None = Field(None, description="Target Overnight Rate")
    rate_lower: float | None = Field(None, description="Target Overnight Rate")
    source: str = "boc_calendar"
