"""Tests for the FOMC module."""

from datetime import date
from unittest.mock import patch

import httpx
import pytest

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries.fomc import fetcher
from lseg_toolkit.timeseries.fomc.models import FOMCMeeting

CALENDAR_HTML = """
<div class="panel panel-default">
    <div class="panel-heading"><h4><a id="2026">2026 FOMC Meetings</a></h4></div>
    <div class="row fomc-meeting">
        <div class="fomc-meeting__month"><strong>January</strong></div>
        <div class="fomc-meeting__date">27-28</div>
    </div>
    <div class="fomc-meeting--shaded row fomc-meeting">
        <div class="fomc-meeting__month"><strong>March</strong></div>
        <div class="fomc-meeting__date">17-18*</div>
    </div>
</div>
<div class="panel panel-default">
    <div class="panel-heading"><h4><a id="2027">2027 FOMC Meetings</a></h4></div>
    <div class="row fomc-meeting">
        <div class="fomc-meeting__month"><strong>Jan/Feb</strong></div>
        <div class="fomc-meeting__date">31-1</div>
    </div>
    <div class="fomc-meeting--shaded row fomc-meeting">
        <div class="fomc-meeting__month"><strong>March</strong></div>
        <div class="fomc-meeting__date">16-17*</div>
    </div>
</div>
</body>
"""


def test_statement_dates_request_only_indexes(monkeypatch):
    monkeypatch.setattr(fetcher, "_FIRST_STATEMENT_YEAR", 2005)
    pages = {
        "fomccalendars.htm": """
            <div class="row fomc-meeting">
              Statement: <a href="/newsevents/pressreleases/monetary20080122a.htm">
                HTML</a>
              <a href="/newsevents/pressreleases/monetary20080122a.htm">HTML</a>
              <a href="/newsevents/pressreleases/monetary20070131a.htm">HTML</a>
              <a href="/newsevents/pressreleases/monetary20080201a1.htm">
                Implementation Note</a>
              <a href="/monetarypolicy/fomcminutes20080318.htm">Minutes</a>
              <a href="/newsevents/pressreleases/monetary20990128a.htm">HTML</a>
            </div>""",
        "fomchistorical2005.htm": """
            <a href="/boarddocs/press/monetary/2005/20050202/default.htm">
              Statement</a>
            <a href='/boarddocs/press/monetary/2005/20050322/'>
              <strong>Statement</strong></a>
            <a href="/monetarypolicy/files/FOMC20050503.pdf">Transcript</a>""",
        "fomchistorical2006.htm": """
            <a href="/newsevents/pressreleases/monetary20061212a.htm">Statement</a>
            <a href="/newsevents/pressreleases/monetary20060703a.htm">Other news</a>
            <a href="/monetarypolicy/files/fomcstatement20060131.pdf">Statement</a>
            <a href="/monetarypolicy/files/fomcstatement20060231.pdf">Statement</a>
            <a href="/monetarypolicy/files/fomcstatement20041214.pdf">Statement</a>
            """,
    }
    requested = []

    def respond(request):
        requested.append(request.url.path)
        return httpx.Response(200, text=pages[request.url.path.split("/")[-1]])

    client = httpx.Client(transport=httpx.MockTransport(respond))
    with patch.object(httpx, "Client", return_value=client) as factory:
        assert fetcher.fetch_fomc_dates_from_fedtools() == [
            date(2005, 2, 2),
            date(2005, 3, 22),
            date(2006, 1, 31),
            date(2006, 12, 12),
            date(2007, 1, 31),
            date(2008, 1, 22),
        ]
    factory.assert_called_once()
    assert client.is_closed
    assert requested == [f"/monetarypolicy/{name}" for name in pages]


@pytest.mark.parametrize("status", [200, 503])
def test_missing_archive_is_not_silently_skipped(status):
    def respond(request):
        if request.url.path.endswith("fomccalendars.htm"):
            return httpx.Response(
                200,
                text=(
                    '<a href="/newsevents/pressreleases/monetary20250129a.htm">HTML</a>'
                ),
            )
        return httpx.Response(status, text="<h4>Historical materials</h4>")

    client = httpx.Client(transport=httpx.MockTransport(respond))
    with (
        patch.object(httpx, "Client", return_value=client),
        pytest.raises(DataRetrievalError),
    ):
        fetcher.fetch_fomc_dates_from_fedtools()
    assert client.is_closed


class TestCalendarScraper:
    def test_parse_future_fomc_meetings_filters_past_rows(self):
        from lseg_toolkit.timeseries.fomc.calendar_scraper import (
            parse_future_fomc_meetings,
        )

        meetings = parse_future_fomc_meetings(
            CALENDAR_HTML,
            today=date(2026, 2, 1),
        )

        assert [meeting.meeting_date for meeting in meetings] == [
            date(2026, 3, 18),
            date(2027, 2, 1),
            date(2027, 3, 17),
        ]

    def test_parse_future_fomc_meetings_handles_cross_month_rows(self):
        from lseg_toolkit.timeseries.fomc.calendar_scraper import (
            parse_future_fomc_meetings,
        )

        meetings = parse_future_fomc_meetings(
            CALENDAR_HTML,
            today=date(2027, 1, 1),
        )

        assert meetings[0].meeting_start_date == date(2027, 1, 31)
        assert meetings[0].meeting_date == date(2027, 2, 1)
        assert meetings[0].source == "fed_calendar"
        assert meetings[1].has_sep is True


class TestFetchFOMCMeetings:
    @patch("lseg_toolkit.timeseries.fomc.fetcher.fetch_future_fomc_meetings")
    @patch("lseg_toolkit.timeseries.fomc.fetcher.fetch_fomc_dates_from_fedtools")
    @patch("lseg_toolkit.timeseries.fomc.fetcher.fetch_fed_funds_rate_history")
    def test_fetch_fomc_meetings_merges_future_schedule(
        self,
        mock_rate_history,
        mock_fedtools,
        mock_future,
    ):
        from lseg_toolkit.timeseries.fomc.fetcher import fetch_fomc_meetings

        mock_fedtools.return_value = [date(2026, 1, 28)]
        mock_rate_history.return_value = [
            {"date": date(2026, 1, 28), "upper": 4.50, "lower": 4.25}
        ]
        mock_future.return_value = [
            FOMCMeeting(
                meeting_date=date(2026, 3, 18),
                meeting_start_date=date(2026, 3, 17),
                source="fed_calendar",
                has_sep=True,
                has_presser=True,
            )
        ]

        meetings = fetch_fomc_meetings()

        assert [meeting.meeting_date for meeting in meetings] == [
            date(2026, 1, 28),
            date(2026, 3, 18),
        ]
        assert meetings[0].source == "fedtools"
        assert meetings[0].rate_upper == 4.50
        assert meetings[1].source == "fed_calendar"

    @patch("lseg_toolkit.timeseries.fomc.fetcher.fetch_future_fomc_meetings")
    @patch("lseg_toolkit.timeseries.fomc.fetcher.fetch_fomc_dates_from_fedtools")
    @patch("lseg_toolkit.timeseries.fomc.fetcher.fetch_fed_funds_rate_history")
    def test_fetch_fomc_meetings_can_fallback_when_fred_key_missing(
        self,
        mock_rate_history,
        mock_fedtools,
        mock_future,
    ):
        from lseg_toolkit.timeseries.fomc.fetcher import fetch_fomc_meetings

        mock_fedtools.return_value = [date(2025, 1, 29)]
        mock_rate_history.side_effect = ValueError(
            "FRED_API_KEY environment variable not set"
        )
        mock_future.return_value = []

        meetings = fetch_fomc_meetings(allow_missing_rate_history=True)

        assert len(meetings) == 1
        assert meetings[0].meeting_date == date(2025, 1, 29)
        assert meetings[0].rate_upper is None
        assert meetings[0].rate_lower is None


def test_spaced_headings_december_rollover_and_reversed_dates():
    from lseg_toolkit.timeseries.fomc import parse_future_fomc_meetings

    html = (
        CALENDAR_HTML.replace("<h4><a", "<h4> \n <a")
        .replace("Jan/Feb", "Dec/Jan")
        .replace("16-17*", "17-16*")
    )
    meetings = parse_future_fomc_meetings(html, today=date(2027, 1, 1))
    assert [(m.meeting_start_date, m.meeting_date) for m in meetings] == [
        (date(2027, 12, 31), date(2028, 1, 1))
    ]
