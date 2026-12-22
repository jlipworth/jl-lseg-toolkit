"""Bank-specific calendar and rate scraper regressions."""

from datetime import date, datetime
from io import BytesIO
from unittest.mock import patch

import httpx
import openpyxl
import pytest

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries.boe.models import RateDecision
from lseg_toolkit.timeseries.ecb.models import ECBMeeting


def serve(pages):
    """Answer requests from a {path: body or status} table and record the paths."""
    requested = []

    def respond(request):
        path = request.url.path
        requested.append(path)
        body = pages.get(path, 404)
        if isinstance(body, int):
            return httpx.Response(body)
        content = body if isinstance(body, bytes) else body.encode()
        return httpx.Response(200, content=content)

    client = httpx.Client(transport=httpx.MockTransport(respond))
    return patch.object(httpx, "Client", return_value=client), requested


BOE_HTML = """
<html><body>
<ul>
  <li>6 February 2026</li>
  <li>20 March 2026</li>
  <li>8 May 2026</li>
</ul>
</body></html>
"""

# Sample shape mirroring BoE Interactive Database response (IUDBEDR daily).
BOE_IADB_HTML = """
<TABLE>
<tr><td width="75" align="right" nowrap>04 Aug 16</td><td align="right">0.25</td></tr>
<tr><td width="75" align="right" nowrap>05 Aug 16</td><td align="right">0.25</td></tr>
<tr><td width="75" align="right" nowrap>02 Nov 17</td><td align="right">0.50</td></tr>
<tr><td width="75" align="right" nowrap>03 Nov 17</td><td align="right">0.50</td></tr>
<tr><td width="75" align="right" nowrap>02 Aug 18</td><td align="right">0.75</td></tr>
</TABLE>
"""


class TestBoECalendarScraper:
    def test_parse_filters_past_dates(self):
        from lseg_toolkit.timeseries.boe.calendar_scraper import (
            parse_future_boe_meetings,
        )

        meetings = parse_future_boe_meetings(BOE_HTML, today=date(2026, 3, 1))
        assert [m.meeting_date for m in meetings] == [
            date(2026, 3, 20),
            date(2026, 5, 8),
        ]

    def test_parse_section_header_year_inheritance(self):
        """Live BoE page lists dates under 'YYYY confirmed/provisional dates'
        section headers; year is not repeated on the row.
        """
        from lseg_toolkit.timeseries.boe.calendar_scraper import (
            parse_future_boe_meetings,
        )

        live_html = """
        2026 confirmed dates
        Thursday 5 February
        Thursday 19 March
        Thursday 30 April
        Thursday 18 June
        Thursday 30 July
        Thursday 17 September
        Thursday 5 November
        Thursday 17 December
        2027 provisional dates
        Thursday 4 February
        Thursday 18 March
        Thursday 29 April
        Thursday 17 June
        Thursday 29 July
        Thursday 16 September
        Thursday 4 November
        Thursday 16 December
        """
        meetings = parse_future_boe_meetings(live_html, today=date(2026, 4, 1))
        dates = [m.meeting_date for m in meetings]
        # 2026 dates from April onwards
        assert date(2026, 4, 30) in dates
        assert date(2026, 6, 18) in dates
        assert date(2026, 12, 17) in dates
        # All 8 2027 dates should be present
        assert date(2027, 2, 4) in dates
        assert date(2027, 12, 16) in dates
        # Past dates filtered
        assert date(2026, 2, 5) not in dates
        assert date(2026, 3, 19) not in dates
        # Total = 6 (2026 future) + 8 (2027) = 14
        assert len(dates) == 14


class TestBankRateScraper:
    def test_parse_iadb_html_extracts_rate_history(self):
        from lseg_toolkit.timeseries.boe.bank_rate_scraper import (
            parse_boe_bank_rate_html,
        )

        history = parse_boe_bank_rate_html(BOE_IADB_HTML)
        assert history == {
            date(2016, 8, 4): 0.25,
            date(2016, 8, 5): 0.25,
            date(2017, 11, 2): 0.50,
            date(2017, 11, 3): 0.50,
            date(2018, 8, 2): 0.75,
        }

    def test_derive_decision_dates_filters_to_changes(self):
        from lseg_toolkit.timeseries.boe.bank_rate_scraper import (
            derive_decision_dates,
            parse_boe_bank_rate_html,
        )

        dates = derive_decision_dates(parse_boe_bank_rate_html(BOE_IADB_HTML))
        # First observation is always a "change" (no prior); subsequent only on diff.
        assert dates == [
            date(2016, 8, 4),
            date(2017, 11, 2),
            date(2018, 8, 2),
        ]


def voting_workbook(*dates):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Bank Rate Decisions"
    sheet.append([None, "Meetings", None, 56])
    for day in dates:
        sheet.append([None, datetime(day.year, day.month, day.day), 0.05, 0.05])
    output = BytesIO()
    book.save(output)
    return output.getvalue()


class TestFetchBoEMeetings:
    RATES = {
        date(1997, 5, 1): 6.0,
        date(1997, 5, 6): 6.25,
        date(1997, 6, 6): 6.5,
        date(1997, 7, 10): 6.5,
    }

    def test_decision_dates_come_from_the_voting_record(self):
        from lseg_toolkit.timeseries.boe.calendar_scraper import (
            BOE_VOTING_URL,
            fetch_decision_dates,
        )

        days = [date(1997, 6, 6), date(1997, 7, 10)]
        served, _ = serve({httpx.URL(BOE_VOTING_URL).path: voting_workbook(*days)})
        with served:
            assert fetch_decision_dates() == days

    @pytest.mark.parametrize(
        "body",
        [b"<html>Not found</html>", voting_workbook()],
        ids=["not a workbook", "no decisions"],
    )
    def test_unreadable_voting_record_is_an_error(self, body):
        from lseg_toolkit.timeseries.boe.calendar_scraper import (
            BOE_VOTING_URL,
            fetch_decision_dates,
        )

        served, _ = serve({httpx.URL(BOE_VOTING_URL).path: body})
        with served, pytest.raises(DataRetrievalError):
            fetch_decision_dates()

    @patch("lseg_toolkit.timeseries.boe.fetcher.fetch_future_boe_meetings")
    @patch("lseg_toolkit.timeseries.boe.fetcher.fetch_decision_dates")
    @patch("lseg_toolkit.timeseries.boe.fetcher.fetch_boe_bank_rate_history")
    def test_holds_and_changes_before_the_mpc(self, mock_rate, mock_dates, mock_future):
        from lseg_toolkit.timeseries.boe.fetcher import fetch_boe_meetings

        mock_rate.return_value = self.RATES
        mock_dates.return_value = [date(1997, 6, 6), date(1997, 7, 10)]
        mock_future.return_value = []
        meetings = fetch_boe_meetings()
        # The first observation, 1997-05-01, is not a decision.
        assert [(m.meeting_date, m.rate_upper, m.decision) for m in meetings] == [
            (date(1997, 5, 6), 6.25, None),
            (date(1997, 6, 6), 6.5, RateDecision.HIKE),
            (date(1997, 7, 10), 6.5, RateDecision.HOLD),
        ]


def test_section_does_not_relabel_footer_dates():
    from lseg_toolkit.timeseries.boe import parse_future_boe_meetings

    html = """
    2027 provisional dates
    Thursday 4 February
    Thursday 19 March 2026
    <footer>Thursday 7 October</footer>
    """
    meetings = parse_future_boe_meetings(html, today=date(2026, 1, 1))
    assert [m.meeting_date for m in meetings] == [date(2027, 2, 4)]


BOC_HTML = """
<html><body>
<p>March 12, 2026 Interest Rate Announcement</p>
<p>April 16, 2026 Interest Rate Announcement and Monetary Policy Report</p>
<p>April 30, 2026 Summary of Deliberations</p>
<p>June 4, 2026 Interest Rate Announcement</p>
</body></html>
"""


class TestBoCCalendarScraper:
    def test_parse_filters_past_dates_and_non_decision_rows(self):
        """Excludes past dates AND non-'Interest Rate Announcement' rows."""
        from lseg_toolkit.timeseries.boc.calendar_scraper import (
            parse_future_boc_meetings,
        )

        meetings = parse_future_boc_meetings(BOC_HTML, today=date(2026, 4, 1))
        # April 30 is filtered out — it's a 'Summary of Deliberations'.
        assert [m.meeting_date for m in meetings] == [
            date(2026, 4, 16),
            date(2026, 6, 4),
        ]


BOC_RATE_PAGE = """
<table id="target-table"><tr><th>Date*</th><th>Target (%)</th></tr>
<tr><th data-date="2024-07-24">July 24, 2024</th><td>4.50</td></tr>
<tr><th data-date="2024-06-05">June 5, 2024</th><td>4.75</td></tr>
</table>
<p data-date="2023-01-01">Unrelated</p>
"""
BOC_SITEMAP = """<sitemapindex>
<sitemap><loc>https://www.bankofcanada.ca/wp-sitemap-posts-post-1.xml</loc></sitemap>
<sitemap><loc>https://www.bankofcanada.ca/wp-sitemap-posts-page-1.xml</loc></sitemap>
</sitemapindex>"""
BOC_POSTS = """<urlset>
<url><loc>https://www.bankofcanada.ca/2020/03/fad-press-release-2020-03-04/</loc></url>
<url><loc>https://www.bankofcanada.ca/2020/03/staff-working-paper-2020-5/</loc></url>
</urlset>"""


class TestBoCDecisionDates:
    RATE_PAGE = "/core-functions/monetary-policy/key-interest-rate/"

    def pages(self):
        return {
            self.RATE_PAGE: BOC_RATE_PAGE,
            "/wp-sitemap.xml": BOC_SITEMAP,
            "/wp-sitemap-posts-post-1.xml": BOC_POSTS,
        }

    def test_first_run_reads_the_archive(self):
        from lseg_toolkit.timeseries.boc.calendar_scraper import fetch_decision_dates

        served, requested = serve(self.pages())
        with served:
            dates = fetch_decision_dates()
        assert dates == [
            # Three announcements were published under other addresses.
            date(2010, 3, 2),
            date(2020, 3, 4),
            date(2020, 3, 13),
            date(2020, 3, 27),
            date(2024, 6, 5),
            date(2024, 7, 24),
        ]
        assert len(requested) == 3

    def test_later_runs_read_one_page(self):
        from lseg_toolkit.timeseries.boc.calendar_scraper import fetch_decision_dates

        known = [date(year, 6, 5) for year in range(2009, 2025)]
        served, requested = serve(self.pages())
        with served:
            assert fetch_decision_dates(known) == [*known, date(2024, 7, 24)]
        assert requested == [self.RATE_PAGE]

    @pytest.mark.parametrize("missing", [date(2024, 6, 5), date(2020, 6, 5)])
    def test_a_gap_in_the_known_dates_reads_the_archive(self, missing):
        from lseg_toolkit.timeseries.boc.calendar_scraper import fetch_decision_dates

        known = {date(year, 6, 5) for year in range(2009, 2025)} - {missing}
        served, requested = serve(self.pages())
        with served:
            fetch_decision_dates(known | {date(2024, 1, 24)})
        assert "/wp-sitemap.xml" in requested

    @pytest.mark.parametrize("missing", [RATE_PAGE, "/wp-sitemap-posts-post-1.xml"])
    @pytest.mark.parametrize("body", [503, "<html></html>"])
    def test_missing_source_is_an_error(self, missing, body):
        from lseg_toolkit.timeseries.boc.calendar_scraper import fetch_decision_dates

        served, _ = serve(self.pages() | {missing: body})
        with served, pytest.raises(DataRetrievalError):
            fetch_decision_dates()

    @patch("lseg_toolkit.timeseries.boc.fetcher.fetch_future_boc_meetings", list)
    @patch("lseg_toolkit.timeseries.boc.fetcher.fetch_decision_dates")
    @patch("lseg_toolkit.timeseries.boc.fetcher.fetch_target_rate_history")
    def test_cut_is_dated_by_its_announcement(self, mock_rate, mock_dates):
        from lseg_toolkit.timeseries.boc.fetcher import fetch_boc_meetings

        mock_dates.return_value = [date(2024, 4, 10), date(2024, 6, 5)]
        mock_rate.return_value = {
            date(2024, 4, 10): 5.0,
            date(2024, 4, 11): 5.0,
            date(2024, 6, 5): 5.0,
            date(2024, 6, 6): 4.75,
        }
        first, cut = fetch_boc_meetings()
        assert first.meeting_date == date(2024, 4, 10)
        assert (cut.meeting_date, cut.rate_change_bps) == (date(2024, 6, 5), -25)


def ecb_year(*days, title="Monetary policy decisions"):
    return "".join(
        f'<dt isoDate="{day}"><div class="date">{day}</div></dt><dd>'
        f'<div class="title"><a href="/press/pr/date/x.en.html"  >{title}</a></div>'
        '<div class="title"><a href="/press/pr/date/y.en.html">Other release</a></div>'
        "</dd>"
        '<dt isoDate="1999-12-31"></dt><dd><div class="title">'
        '<a href="/press/accounts/x.en.html">Meeting of 1-2 June</a></div></dd>'
        for day in days
    )


class TestECBDecisionDates:
    TODAY = date(2002, 1, 3)

    def pages(self):
        path = "/press/govcdec/mopo/{}/html/index_include.en.html"
        return {
            path.format(1999): ecb_year("1999-01-07"),
            path.format(2000): ecb_year(
                "2000-02-03", title="Monetary Policy Decisions"
            ),
            path.format(2001): ecb_year("2001-09-17", "2001-09-13"),
            # The page for a new year appears with its first decision.
            path.format(2002): 404,
        }

    def test_first_run_reads_every_year(self):
        from lseg_toolkit.timeseries.ecb.calendar_scraper import fetch_decision_dates

        served, requested = serve(self.pages())
        with served:
            assert fetch_decision_dates(today=self.TODAY) == [
                date(1999, 1, 7),
                date(2000, 2, 3),
                date(2001, 9, 13),
                date(2001, 9, 17),
            ]
        assert sorted(requested) == sorted(self.pages())

    def test_later_runs_read_from_the_last_known_year(self):
        from lseg_toolkit.timeseries.ecb.calendar_scraper import fetch_decision_dates

        known = [date(1999, 1, 7), date(2000, 2, 3), date(2001, 9, 13)]
        served, requested = serve(self.pages())
        with served:
            dates = fetch_decision_dates(known, today=self.TODAY)
        assert dates == [*known, date(2001, 9, 17)]
        assert sorted(requested) == sorted(self.pages())[2:]

    @pytest.mark.parametrize(
        "position,body", [(1, 404), (1, "<html></html>"), (3, 503)]
    )
    def test_missing_year_is_an_error(self, position, body):
        from lseg_toolkit.timeseries.ecb.calendar_scraper import fetch_decision_dates

        pages = self.pages()
        pages[sorted(pages)[position]] = body
        served, _ = serve(pages)
        with served, pytest.raises(DataRetrievalError):
            fetch_decision_dates(today=self.TODAY)


ECB_HTML = """
<html><body>
<dt><time datetime="2026-03-11">Wednesday, 11 March 2026</time></dt>
<dt><time datetime="2026-04-29">Wednesday, 29 April 2026</time></dt>
<dt><time datetime="2026-06-10">Wednesday, 10 June 2026</time></dt>
</body></html>
"""


class TestECBCalendarScraper:
    def test_parse_filters_past_dates(self):
        from lseg_toolkit.timeseries.ecb.calendar_scraper import (
            parse_future_ecb_meetings,
        )

        meetings = parse_future_ecb_meetings(ECB_HTML, today=date(2026, 4, 1))
        assert [m.meeting_date for m in meetings] == [
            date(2026, 4, 29),
            date(2026, 6, 10),
        ]

    def test_parse_dedupes_repeats(self):
        from lseg_toolkit.timeseries.ecb.calendar_scraper import (
            parse_future_ecb_meetings,
        )

        repeated = ECB_HTML + ECB_HTML
        meetings = parse_future_ecb_meetings(repeated, today=date(2026, 1, 1))
        dates = [m.meeting_date for m in meetings]
        assert len(dates) == len(set(dates))

    def test_parse_live_ddmmyyyy_format_filters_to_day2(self):
        """Live ECB calendar uses 'DD/MM/YYYY <description>' rows.

        Only Day 2 of monetary-policy meetings (followed by press conference)
        announces the rate decision. Day 1, non-monetary, and General Council
        rows must be filtered out.
        """
        from lseg_toolkit.timeseries.ecb.calendar_scraper import (
            parse_future_ecb_meetings,
        )

        live_html = """
        29/04/2026 Governing Council of the ECB: monetary policy meeting in Frankfurt (Day 1)
        30/04/2026 Governing Council of the ECB: monetary policy meeting in Frankfurt (Day 2), followed by press conference
        20/05/2026 Governing Council of the ECB: non-monetary policy meeting in Frankfurt
        25/06/2026 General Council meeting of the ECB (virtual)
        10/06/2026 Governing Council of the ECB: monetary policy meeting in Frankfurt (Day 1)
        11/06/2026 Governing Council of the ECB: monetary policy meeting in Frankfurt (Day 2), followed by press conference
        """
        meetings = parse_future_ecb_meetings(live_html, today=date(2026, 4, 1))
        assert [m.meeting_date for m in meetings] == [
            date(2026, 4, 30),
            date(2026, 6, 11),
        ]


class TestFetchECBMeetings:
    @patch("lseg_toolkit.timeseries.ecb.fetcher.fetch_future_ecb_meetings")
    @patch("lseg_toolkit.timeseries.ecb.fetcher.fetch_decision_dates")
    @patch("lseg_toolkit.timeseries.ecb.fetcher.fetch_dfr_history")
    def test_merges_future_with_historical(self, mock_dfr, mock_dates, mock_future):
        from lseg_toolkit.timeseries.ecb.fetcher import fetch_ecb_meetings

        mock_dates.return_value = [date(2024, 4, 11), date(2024, 6, 6)]
        # Announced on 6 June, in effect from 12 June.
        mock_dfr.return_value = {
            date(2024, 4, 18): 4.0,
            date(2024, 6, 6): 4.0,
            date(2024, 6, 12): 3.75,
            date(2024, 6, 13): 3.75,
        }
        mock_future.return_value = [
            ECBMeeting(meeting_date=date(2026, 3, 11), source="ecb_calendar")
        ]

        first, cut, future = fetch_ecb_meetings()
        assert (first.meeting_date, first.rate_upper) == (date(2024, 4, 11), 4.0)
        assert (cut.meeting_date, cut.rate_change_bps) == (date(2024, 6, 6), -25)
        assert future.meeting_date == date(2026, 3, 11)
