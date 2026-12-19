"""Pydantic models for Bank of England MPC meetings."""

from datetime import date

from pydantic import Field

from lseg_toolkit.timeseries._meetings.models import BaseMeeting
from lseg_toolkit.timeseries._meetings.models import RateDecision as RateDecision


class BoEMeeting(BaseMeeting):
    """Bank of England MPC monetary-policy meeting record.

    rate_upper == rate_lower == Bank Rate (single policy rate).
    """

    meeting_date: date = Field(..., description="MPC announcement date")
    rate_upper: float | None = Field(None, description="Bank Rate")
    rate_lower: float | None = Field(None, description="Bank Rate")
    source: str = "boe_calendar"
