"""Scraper for Bank of Canada Fixed Announcement Date schedule."""

from __future__ import annotations

import re
from datetime import date

from lseg_toolkit.timeseries._meetings.calendar import (
    MONTH_PATTERN,
    MONTHS,
    calendar_text,
    fetch_html,
)
from lseg_toolkit.timeseries.boc.models import BoCMeeting

# /upcoming-events lists each scheduled "Interest Rate Announcement" alongside
# unrelated items (Summary of Deliberations, Market Operations, ...). Filter
# the rows that carry the announcement label since those are the FAD decision
# dates.
BOC_CALENDAR_URL = (
    "https://www.bankofcanada.ca/press/upcoming-events/"
    "?upcoming_event_category=key-interest-rate-decision"
)

_ROW_RE = re.compile(
    r"(?P<month>" + MONTH_PATTERN + r")\s+"
    r"(?P<day>\d{1,2}),?\s+"
    r"(?P<year>\d{4})\s*"
    # Description bounded by lookahead at next date or end-of-line so rows
    # never bleed into adjacent entries after whitespace normalization.
    r"(?P<desc>.*?)(?=\s*(?:" + MONTH_PATTERN + r")\s+\d{1,2},?\s+\d{4}|$)",
    re.IGNORECASE | re.DOTALL,
)


def fetch_boc_calendar_html(url: str = BOC_CALENDAR_URL) -> str:
    return fetch_html(url)


def _is_rate_announcement(desc: str) -> bool:
    """Filter rule: only 'Interest Rate Announcement' rows are decisions.

    Excludes 'Summary of Deliberations', 'Market Operations', etc.
    """
    return "interest rate announcement" in desc.lower()


def parse_future_boc_meetings(
    html: str,
    *,
    today: date | None = None,
) -> list[BoCMeeting]:
    if today is None:
        today = date.today()

    text = calendar_text(html)

    dates: set[date] = set()
    for match in _ROW_RE.finditer(text):
        if not _is_rate_announcement(match.group("desc")):
            continue
        d = date(
            int(match.group("year")),
            MONTHS[match.group("month").lower()],
            int(match.group("day")),
        )
        if d >= today:
            dates.add(d)
    return [BoCMeeting(meeting_date=day) for day in sorted(dates)]


def fetch_future_boc_meetings(
    *, today: date | None = None, url: str = BOC_CALENDAR_URL
) -> list[BoCMeeting]:
    return parse_future_boc_meetings(fetch_boc_calendar_html(url), today=today)
