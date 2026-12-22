"""FOMC statement dates and schedules from the Fed, target bounds from FRED."""

from __future__ import annotations

import re
from collections.abc import Collection
from datetime import date, timedelta
from urllib.parse import urljoin

import httpx

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries._meetings import fred, history
from lseg_toolkit.timeseries._meetings.calendar import (
    calendar_client,
    calendar_text,
    get_pages,
)
from lseg_toolkit.timeseries._meetings.fred import get_fred_api_key
from lseg_toolkit.timeseries.fomc.calendar_scraper import (
    FED_FOMC_CALENDAR_URL,
    parse_future_fomc_meetings,
)
from lseg_toolkit.timeseries.fomc.models import FOMCMeeting


def fetch_fed_funds_rate_history(
    api_key: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[dict]:
    """
    Fetch Fed Funds target rate history from FRED.

    Returns both upper (DFEDTARU) and lower (DFEDTARL) bounds.
    """
    series = fred.fetch_series(
        ("DFEDTARU", "DFEDTARL"),
        get_fred_api_key() if api_key is None else api_key,
        start_date,
        end_date,
    )
    upper, lower = series["DFEDTARU"], series["DFEDTARL"]
    return [
        {"date": d, "upper": upper[d], "lower": lower[d]}
        for d in sorted(upper.keys() & lower.keys())
    ]


FOMC_SOURCE = "fedtools"
_FIRST_STATEMENT_YEAR = 1994
_LINK = re.compile(
    r"""<a\b[^>]*?\bhref\s*=\s*["']([^"']+)["'][^>]*>(.*?)</a>""", re.I | re.S
)
_RELEASE = re.compile(r"/pressreleases/monetary(\d{8})a\.htm$", re.I)


def _statement_dates(response: httpx.Response, year: int | None = None) -> set[date]:
    """Read release dates from links, including legacy /YYYYMMDD/ archive paths."""
    response.raise_for_status()
    dates = set()
    today = date.today()
    for href, label in _LINK.findall(response.text):
        path = href.strip().partition("?")[0].partition("#")[0]
        # Annual archives include other monetary releases. The rolling calendar
        # labels its statement links "HTML" instead of "Statement".
        text = calendar_text(label).lower()
        if text in {"statement", "fomc statement"}:
            match = re.search(r"(?<!\d)(\d{8})(?!\d)", path)
        elif year is None or text == "html":
            match = _RELEASE.search(path)
        else:
            continue
        if not match:
            continue
        try:
            day = date.fromisoformat(match[1])
        except ValueError:
            continue
        if day.year < _FIRST_STATEMENT_YEAR or day > today:
            continue
        if year is None or day.year == year:
            dates.add(day)
    if not dates:
        raise DataRetrievalError(f"No FOMC statement dates found at {response.url}")
    return dates


def _download_calendar(known_dates: Collection[date] = ()) -> tuple[list[date], str]:
    """Return all statement dates and the calendar page, which has the schedule too.

    Annual archives are requested only for years without a known date.
    """
    with calendar_client() as client:
        calendar = client.get(FED_FOMC_CALENDAR_URL)
        dates = _statement_dates(calendar)
        # The rolling calendar's first year moves as the Fed archives meetings.
        known_years = {day.year for day in known_dates}
        years = [
            year
            for year in range(_FIRST_STATEMENT_YEAR, min(dates).year)
            if year not in known_years
        ]
        urls = [
            urljoin(FED_FOMC_CALENDAR_URL, f"fomchistorical{year}.htm")
            for year in years
        ]
        for year, page in zip(years, get_pages(client, urls), strict=True):
            dates |= _statement_dates(page, year)
    return sorted(dates.union(known_dates)), calendar.text


def fetch_fomc_dates_from_fedtools() -> list[date]:
    """Keep the FedTools API while reading only the Fed's statement indexes."""
    return _download_calendar()[0]


def build_fomc_meetings(
    dates: list[date],
    rate_history: list[dict] | None = None,
) -> list[FOMCMeeting]:
    """
    Build historical FOMCMeeting records from meeting dates and FRED rate history.
    """
    rates = {
        row["date"]: (row["upper"], row["lower"])
        for row in rate_history or []
        if row.get("upper") is not None and row.get("lower") is not None
    }
    return history.build_history(
        dates,
        rates,
        lambda day: FOMCMeeting(
            meeting_date=day,
            meeting_start_date=day - timedelta(days=1),
            has_sep=day.month in (3, 6, 9, 12),
            has_presser=True,
            source=FOMC_SOURCE,
        ),
        # FRED dates a new target range from the day after the statement.
        effective_lag=timedelta(days=1),
    )


def fetch_fomc_meetings(
    api_key: str | None = None,
    allow_missing_rate_history: bool = False,
    known_dates: Collection[date] = (),
) -> list[FOMCMeeting]:
    """
    Fetch historical FOMC meetings and append future scheduled meetings.

    Pass the statement dates already stored to skip the archives of their years.
    """
    dates, calendar = _download_calendar(known_dates)

    rates = fred.fetch_history(
        fetch_fed_funds_rate_history, api_key, allow_missing_rate_history
    )
    historical = build_fomc_meetings(dates, rates)
    return history.with_schedule(
        historical, lambda: parse_future_fomc_meetings(calendar)
    )


def fetch_all_fomc_meetings(api_key: str | None = None) -> list[FOMCMeeting]:
    """Fetch complete FOMC meeting history plus future scheduled meetings."""
    return fetch_fomc_meetings(api_key=api_key)
