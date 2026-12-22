"""Scraper for ECB Governing Council monetary-policy meeting calendar."""

from __future__ import annotations

import re
from collections.abc import Collection
from datetime import date

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries._meetings.calendar import (
    MONTH_PATTERN,
    MONTHS,
    calendar_client,
    calendar_text,
    fetch_html,
    get_pages,
)
from lseg_toolkit.timeseries.ecb.models import ECBMeeting

ECB_CALENDAR_URL = "https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html"

# One page per year of everything published about monetary policy decisions.
_DECISIONS_URL = (
    "https://www.ecb.europa.eu/press/govcdec/mopo/{}/html/index_include.en.html"
)
_FIRST_YEAR = 1999
_DAY_RE = re.compile(
    r'<dt\b[^>]*\bisoDate="(\d{4}-\d{2}-\d{2})"(.*?)(?=<dt\b|\Z)', re.S | re.I
)
_DECISION_RE = re.compile(
    r'<a\b[^>]*\bhref="/press/pr/[^"]*"[^>]*>\s*Monetary policy decisions\b', re.I
)

# Live ECB calendar lists each row as "DD/MM/YYYY <description>". The rate
# decision is announced on Day 2 of the monetary-policy meeting (followed by
# press conference). Day 1 sessions, non-monetary meetings, and General Council
# meetings are filtered out.
#
# Legacy long-form regex (kept as fallback for fixture HTML used in tests):
#   "Wednesday, 11 March 2026" → (day, month-name, year)
_ROW_RE_DDMMYYYY = re.compile(
    r"(?P<day>\d{1,2})/(?P<month>\d{1,2})/(?P<year>\d{4})"
    # Description stops at the next date or end-of-line. Use a lazy match
    # with a lookahead so descriptions never bleed into the next row's text.
    r"\s*(?P<desc>.*?)(?=\s*\d{1,2}/\d{1,2}/\d{4}|$)",
)

_ROW_RE_LEGACY = re.compile(
    r"(?P<day>\d{1,2})\s+"
    r"(?P<month_name>" + MONTH_PATTERN + r")\s+"
    r"(?P<year>\d{4})",
    re.IGNORECASE,
)


def _is_rate_decision_row(desc: str) -> bool:
    """Filter rule: only Day 2 / press conference rows announce the decision."""
    desc_l = desc.lower()
    if "non-monetary" in desc_l:
        return False
    if "general council" in desc_l:
        return False
    if "monetary policy" not in desc_l:
        return False
    # Day 2 is when the rate is announced; press conference follows.
    return "day 2" in desc_l or "press conference" in desc_l


def parse_future_ecb_meetings(
    html: str,
    *,
    today: date | None = None,
) -> list[ECBMeeting]:
    """Parse the ECB monetary-policy calendar page into ECBMeeting objects."""
    if today is None:
        today = date.today()

    dates: set[date] = set()

    # Strip HTML tags so date+description appear as adjacent text.
    text = calendar_text(html)

    matched_any = False
    for match in _ROW_RE_DDMMYYYY.finditer(text):
        matched_any = True
        if not _is_rate_decision_row(match.group("desc")):
            continue
        d = date(
            int(match.group("year")),
            int(match.group("month")),
            int(match.group("day")),
        )
        if d >= today:
            dates.add(d)

    # Fallback for fixture HTML (tests) using the long-form date format.
    if not matched_any:
        for match in _ROW_RE_LEGACY.finditer(text):
            d = date(
                int(match.group("year")),
                MONTHS[match.group("month_name").lower()],
                int(match.group("day")),
            )
            if d >= today:
                dates.add(d)

    return [ECBMeeting(meeting_date=day) for day in sorted(dates)]


def fetch_future_ecb_meetings(
    *,
    today: date | None = None,
    url: str = ECB_CALENDAR_URL,
) -> list[ECBMeeting]:
    return parse_future_ecb_meetings(fetch_html(url), today=today)


def fetch_decision_dates(
    known_dates: Collection[date] = (), *, today: date | None = None
) -> list[date]:
    """Return every announcement date since 1999, holds included.

    Pages are requested from the last known year on, and for years without a
    known date.
    """
    today = today or date.today()
    known_years = {day.year for day in known_dates}
    complete = known_years - {max(known_years, default=None)}
    years = [
        year for year in range(_FIRST_YEAR, today.year + 1) if year not in complete
    ]
    dates = set(known_dates)
    with calendar_client() as client:
        pages = get_pages(client, map(_DECISIONS_URL.format, years))
    for year, page in zip(years, pages, strict=True):
        # A new year's page appears with its first decision.
        if year == today.year and page.status_code == 404:
            continue
        found = {
            date.fromisoformat(day)
            for day, entry in _DAY_RE.findall(page.text)
            if page.is_success and _DECISION_RE.search(entry)
        }
        if not found and (year < today.year or page.is_error):
            raise DataRetrievalError(f"No ECB decisions found for {year}")
        dates |= found
    return sorted(dates)
