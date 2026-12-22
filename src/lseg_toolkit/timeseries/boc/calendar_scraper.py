"""Scraper for Bank of Canada Fixed Announcement Date schedule."""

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
from lseg_toolkit.timeseries.boc.models import BoCMeeting

# /upcoming-events lists each scheduled "Interest Rate Announcement" alongside
# unrelated items (Summary of Deliberations, Market Operations, ...). Filter
# the rows that carry the announcement label since those are the FAD decision
# dates.
BOC_CALENDAR_URL = (
    "https://www.bankofcanada.ca/press/upcoming-events/"
    "?upcoming_event_category=key-interest-rate-decision"
)

# The latest dozen announcements; the sitemap lists the press releases since 2009.
_RATE_PAGE_URL = (
    "https://www.bankofcanada.ca/core-functions/monetary-policy/key-interest-rate/"
)
_SITEMAP_URL = "https://www.bankofcanada.ca/wp-sitemap.xml"
_POSTS_RE = re.compile(r"<loc>([^<]*/wp-sitemap-posts-post-\d+\.xml)</loc>")
_RELEASE_RE = re.compile(r"/fad-press-release-(\d{4}-\d{2}-\d{2})/?</loc>")
_TARGET_TABLE_RE = re.compile(r'<table\b[^>]*\bid="target-table".*?</table>', re.S)
_TARGET_DATE_RE = re.compile(r'\bdata-date="(\d{4}-\d{2}-\d{2})"')
_FIRST_YEAR = 2009
# Announcements published under other addresses.
_OTHER_RELEASES = {date(2010, 3, 2), date(2020, 3, 13), date(2020, 3, 27)}

_ROW_RE = re.compile(
    r"(?P<month>" + MONTH_PATTERN + r")\s+"
    r"(?P<day>\d{1,2}),?\s+"
    r"(?P<year>\d{4})\s*"
    # Description bounded by lookahead at next date or end-of-line so rows
    # never bleed into adjacent entries after whitespace normalization.
    r"(?P<desc>.*?)(?=\s*(?:" + MONTH_PATTERN + r")\s+\d{1,2},?\s+\d{4}|$)",
    re.IGNORECASE | re.DOTALL,
)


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
    return parse_future_boc_meetings(fetch_html(url), today=today)


def fetch_decision_dates(known_dates: Collection[date] = ()) -> list[date]:
    """Return every announcement date since 2009, holds included.

    One page is enough when the known dates cover every year up to the latest
    announcements and overlap with those.
    """
    with calendar_client() as client:
        page = client.get(_RATE_PAGE_URL)
        page.raise_for_status()
        table = _TARGET_TABLE_RE.search(page.text)
        recent = _release_dates(_TARGET_DATE_RE, table[0] if table else "")
        years = set(range(_FIRST_YEAR, min(recent).year + 1))
        if years <= {day.year for day in known_dates} and (
            max(known_dates) >= min(recent)
        ):
            return sorted(recent.union(known_dates))

        index = client.get(_SITEMAP_URL)
        index.raise_for_status()
        posts = get_pages(client, _POSTS_RE.findall(index.text))
        for response in posts:
            response.raise_for_status()
    archive = _release_dates(_RELEASE_RE, "".join(post.text for post in posts))
    return sorted(recent | archive | _OTHER_RELEASES | set(known_dates))


def _release_dates(pattern: re.Pattern[str], text: str) -> set[date]:
    dates = {date.fromisoformat(day) for day in pattern.findall(text)}
    if not dates:
        raise DataRetrievalError("No Bank of Canada rate announcements found")
    return dates
