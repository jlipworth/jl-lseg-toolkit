"""FOMC statement dates and schedules from the Fed, target bounds from FRED."""

from __future__ import annotations

import re
from datetime import date, timedelta
from urllib.parse import urljoin

import httpx

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries._meetings import fred, history
from lseg_toolkit.timeseries._meetings.calendar import calendar_client, calendar_text
from lseg_toolkit.timeseries._meetings.fred import FRED_BASE_URL, get_fred_api_key
from lseg_toolkit.timeseries.fomc.calendar_scraper import (
    FED_FOMC_CALENDAR_URL,
    fetch_future_fomc_meetings,
)
from lseg_toolkit.timeseries.fomc.models import FOMCMeeting
from lseg_toolkit.timeseries.fomc.models import RateDecision as RateDecision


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
        base_url=FRED_BASE_URL,
        client_factory=httpx.Client,
    )
    upper, lower = series["DFEDTARU"], series["DFEDTARL"]
    return [
        {"date": d, "upper": upper[d], "lower": lower[d]}
        for d in sorted(upper.keys() & lower.keys())
    ]


_FIRST_STATEMENT_YEAR = 1994
_LINK = re.compile(
    r"""<a\b[^>]*?\bhref\s*=\s*["']([^"']+)["'][^>]*>(.*?)</a>""", re.I | re.S
)
_RELEASE = re.compile(r"/pressreleases/monetary(\d{8})a\.htm$", re.I)


def _statement_dates(
    client: httpx.Client, url: str, year: int | None = None
) -> set[date]:
    """Read release dates from links, including legacy /YYYYMMDD/ archive paths."""
    response = client.get(url)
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
        raise DataRetrievalError(f"No FOMC statement dates found at {url}")
    return dates


def fetch_fomc_dates_from_fedtools() -> list[date]:
    """Keep the FedTools API while reading only the Fed's statement indexes."""
    with calendar_client() as client:
        dates = _statement_dates(client, FED_FOMC_CALENDAR_URL)
        # The rolling calendar's first year moves as the Fed archives meetings.
        for year in range(_FIRST_STATEMENT_YEAR, min(dates).year):
            url = urljoin(FED_FOMC_CALENDAR_URL, f"fomchistorical{year}.htm")
            dates.update(_statement_dates(client, url, year))
    return sorted(dates)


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
            source="fedtools",
        ),
    )


def fetch_fomc_meetings(
    api_key: str | None = None,
    allow_missing_rate_history: bool = False,
) -> list[FOMCMeeting]:
    """
    Fetch historical FOMC meetings and append future scheduled meetings.
    """
    dates = fetch_fomc_dates_from_fedtools()

    rates = fred.fetch_history(
        fetch_fed_funds_rate_history, api_key, allow_missing_rate_history
    )
    historical = build_fomc_meetings(dates, rates)
    return history.with_schedule(historical, fetch_future_fomc_meetings)


def fetch_all_fomc_meetings(api_key: str | None = None) -> list[FOMCMeeting]:
    """Fetch complete FOMC meeting history plus future scheduled meetings."""
    return fetch_fomc_meetings(
        api_key=api_key,
        allow_missing_rate_history=False,
    )
