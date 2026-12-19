"""
Pydantic models for FOMC data.
"""

from lseg_toolkit.timeseries._meetings.models import BaseMeeting
from lseg_toolkit.timeseries._meetings.models import RateDecision as RateDecision


class FOMCMeeting(BaseMeeting):
    """FOMC meeting record."""

    source: str = "fedtools"
