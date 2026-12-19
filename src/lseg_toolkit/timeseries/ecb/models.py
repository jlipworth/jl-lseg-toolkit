"""Pydantic models for ECB Governing Council monetary-policy meetings."""

from datetime import date

from pydantic import Field

from lseg_toolkit.timeseries._meetings.models import BaseMeeting
from lseg_toolkit.timeseries._meetings.models import RateDecision as RateDecision


class ECBMeeting(BaseMeeting):
    """ECB Governing Council monetary-policy meeting record.

    Both rate_upper and rate_lower store the Deposit Facility Rate (DFR);
    DFR is what ESTR tracks, so it is the relevant policy rate for OIS
    decomposition. MRO and marginal-lending rates are intentionally omitted.
    """

    meeting_date: date = Field(..., description="Decision/announcement date")
    rate_upper: float | None = Field(None, description="Deposit Facility Rate (DFR)")
    rate_lower: float | None = Field(None, description="Deposit Facility Rate (DFR)")
    has_presser: bool = True
    source: str = "ecb_calendar"
