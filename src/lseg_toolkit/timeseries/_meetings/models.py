"""Common meeting fields stored by all four banks."""

from datetime import date
from enum import StrEnum

from pydantic import BaseModel


class RateDecision(StrEnum):
    CUT = "cut"
    HIKE = "hike"
    HOLD = "hold"


class BaseMeeting(BaseModel):
    meeting_date: date
    meeting_start_date: date | None = None
    rate_upper: float | None = None
    rate_lower: float | None = None
    rate_change_bps: int | None = None
    decision: RateDecision | None = None
    dissent_count: int = 0
    vote_for: int | None = None
    vote_against: int | None = None
    statement_url: str | None = None
    minutes_url: str | None = None
    is_scheduled: bool = True
    has_sep: bool = False
    has_presser: bool = False
    source: str
