"""
Future FOMC meeting scraping from the Federal Reserve calendar page.
"""

from __future__ import annotations

import re
from datetime import date

from lseg_toolkit.timeseries._meetings.calendar import MONTHS, fetch_html
from lseg_toolkit.timeseries.fomc.models import FOMCMeeting

FED_FOMC_CALENDAR_URL = (
    "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
)

_YEAR_BLOCK_RE = re.compile(
    r"<h4\b[^>]*>\s*<a\b[^>]*>\s*(\d{4})\s+FOMC\s+Meetings\s*</a>\s*</h4>"
    r"(.*?)(?=<h4\b[^>]*>\s*<a\b|</body>|\Z)",
    re.S | re.I,
)
_ROW_RE = re.compile(
    r'<div class="(?:fomc-meeting--shaded )?row fomc-meeting"[^>]*>.*?<div class="[^"]*fomc-meeting__month[^"]*"><strong>([^<]+)</strong></div>.*?<div class="fomc-meeting__date[^"]*">([^<]+)</div>',
    re.S,
)


def fetch_fomc_calendar_html(url: str = FED_FOMC_CALENDAR_URL) -> str:
    """Fetch the official Federal Reserve FOMC calendar page."""
    return fetch_html(url)


def _parse_month_range(month_text: str) -> tuple[int, int]:
    parts = [
        part.strip().lower() for part in month_text.replace("&nbsp;", " ").split("/")
    ]
    if not all(part in MONTHS for part in parts):
        raise ValueError(f"Could not parse month text: {month_text!r}")

    start_month = MONTHS[parts[0]]
    end_month = MONTHS[parts[-1]]
    return start_month, end_month


def _parse_day_range(date_text: str) -> tuple[int, int]:
    cleaned = date_text.strip().replace("*", "").replace("\u2013", "-")
    match = re.search(r"(\d{1,2})(?:\s*-\s*(\d{1,2}))?", cleaned)
    if not match:
        raise ValueError(f"Could not parse day range: {date_text!r}")

    start_day = int(match.group(1))
    end_day = int(match.group(2) or match.group(1))
    return start_day, end_day


def parse_future_fomc_meetings(
    html: str,
    *,
    today: date | None = None,
) -> list[FOMCMeeting]:
    """
    Parse future scheduled FOMC meetings from the official Fed calendar page.

    The page contains recent historical years plus at least one forward-looking
    schedule section. We parse all scheduled meetings and keep only those on or
    after ``today``.
    """
    if today is None:
        today = date.today()

    meetings: list[FOMCMeeting] = []
    for year_text, block in _YEAR_BLOCK_RE.findall(html):
        year = int(year_text)
        for month_text, day_text in _ROW_RE.findall(block):
            try:
                start_month, end_month = _parse_month_range(month_text)
                start_day, end_day = _parse_day_range(day_text)
                start = date(year, start_month, start_day)
                end_year = year + 1 if (start_month, end_month) == (12, 1) else year
                end = date(end_year, end_month, end_day)
            except ValueError:
                continue
            if end < start or end < today:
                continue
            meeting = FOMCMeeting(
                meeting_date=end,
                meeting_start_date=start,
                has_sep=end_month in (3, 6, 9, 12),
                has_presser=True,
                source="fed_calendar",
            )
            meetings.append(meeting)

    meetings.sort(key=lambda meeting: meeting.meeting_date)
    return meetings


def fetch_future_fomc_meetings(
    *,
    today: date | None = None,
    url: str = FED_FOMC_CALENDAR_URL,
) -> list[FOMCMeeting]:
    """Fetch and parse future scheduled FOMC meetings from the Fed website."""
    html = fetch_fomc_calendar_html(url)
    return parse_future_fomc_meetings(html, today=today)
