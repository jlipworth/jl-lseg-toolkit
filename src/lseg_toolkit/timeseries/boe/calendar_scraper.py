"""Scraper for the Bank of England MPC meeting calendar.

The /monetary-policy/upcoming-mpc-dates page lists dates under section
headers like "2026 confirmed dates" / "2027 provisional dates". Each date
inside a section appears as "Thursday 5 February" — the year is *not*
repeated on the row, so the parser tracks the active section header.
"""

from __future__ import annotations

import re
from datetime import date

from lseg_toolkit.timeseries._meetings.calendar import (
    MONTH_PATTERN,
    MONTHS,
    calendar_text,
    fetch_html,
)
from lseg_toolkit.timeseries.boe.models import BoEMeeting

BOE_CALENDAR_URL = "https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates"

# Year section header, e.g. "2026 confirmed dates" or "2027 provisional dates".
_YEAR_HEADER_RE = re.compile(
    r"(?P<year>20\d{2})\s+(?:confirmed|provisional)\s+dates",
    re.IGNORECASE,
)

# Most rows inherit the heading year. An explicit year must match the section.
_SECTION_DATE_RE = re.compile(
    r"(?P<weekday>Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\s*"
    r"(?P<day>\d{1,2})\s+"
    r"(?P<month>" + MONTH_PATTERN + r")\b(?:,?\s+(?P<year>\d{4})\b)?",
    re.IGNORECASE,
)

# Standalone dates are only relevant on pages without schedule headings.
_DATE_FULL_RE = re.compile(
    r"(?P<day>\d{1,2})\s+"
    r"(?P<month>" + MONTH_PATTERN + r")\s+"
    r"(?P<year>20\d{2})",
    re.IGNORECASE,
)


def fetch_boe_calendar_html(url: str = BOE_CALENDAR_URL) -> str:
    return fetch_html(url)


def parse_future_boe_meetings(
    html: str,
    *,
    today: date | None = None,
) -> list[BoEMeeting]:
    """Read each schedule section separately, excluding unrelated footer dates."""
    today = today or date.today()
    text = calendar_text(re.split(r"<footer\b", html, maxsplit=1, flags=re.I)[0])
    headers = list(_YEAR_HEADER_RE.finditer(text))
    dates: set[date] = set()

    def collect(section: str, year: int | None) -> None:
        pattern = _SECTION_DATE_RE if year else _DATE_FULL_RE
        for match in pattern.finditer(section):
            if year and match["year"] and int(match["year"]) != year:
                continue
            try:
                day = date(
                    year or int(match["year"]),
                    MONTHS[match["month"].lower()],
                    int(match["day"]),
                )
            except ValueError:
                continue
            if day >= today:
                dates.add(day)

    if not headers:
        collect(text, None)
    for i, header in enumerate(headers):
        end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        collect(text[header.end() : end], int(header["year"]))
    return [BoEMeeting(meeting_date=day) for day in sorted(dates)]


def fetch_future_boe_meetings(
    *, today: date | None = None, url: str = BOE_CALENDAR_URL
) -> list[BoEMeeting]:
    return parse_future_boe_meetings(fetch_boe_calendar_html(url), today=today)
