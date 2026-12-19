"""Pydantic models for Bank of England MPC meetings."""

from lseg_toolkit.timeseries._meetings.models import BaseMeeting
from lseg_toolkit.timeseries._meetings.models import RateDecision as RateDecision


class BoEMeeting(BaseMeeting):
    """Bank of England MPC monetary-policy meeting record.

    rate_upper == rate_lower == Bank Rate (single policy rate).
    """

    source: str = "boe_calendar"
