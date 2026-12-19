"""Bank-specific calendar and rate scraper regressions."""

from datetime import date
from unittest.mock import patch

from lseg_toolkit.timeseries.boe.models import RateDecision
from lseg_toolkit.timeseries.ecb.models import ECBMeeting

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


class TestFetchBoEMeetings:
    @patch("lseg_toolkit.timeseries.boe.fetcher.fetch_future_boe_meetings")
    @patch("lseg_toolkit.timeseries.boe.fetcher.fetch_boe_bank_rate_history")
    def test_uses_iadb_history_for_decisions(self, mock_rate, mock_future):
        from lseg_toolkit.timeseries.boe.fetcher import fetch_boe_meetings

        mock_rate.return_value = {
            date(2024, 8, 1): 5.00,
            date(2024, 9, 19): 5.00,
            date(2024, 11, 7): 4.75,
        }
        mock_future.return_value = []
        meetings = fetch_boe_meetings()
        # Only rate-change days become meetings (first + on diff).
        decision_dates = [m.meeting_date for m in meetings]
        assert decision_dates == [date(2024, 8, 1), date(2024, 11, 7)]
        assert meetings[1].decision == RateDecision.CUT
        assert meetings[1].rate_change_bps == -25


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
    @patch("lseg_toolkit.timeseries.ecb.fetcher.fetch_dfr_history")
    def test_merges_future_with_historical(self, mock_dfr, mock_future):
        from lseg_toolkit.timeseries.ecb.fetcher import fetch_ecb_meetings

        mock_dfr.return_value = {date(2025, 12, 1): 3.25}
        mock_future.return_value = [
            ECBMeeting(meeting_date=date(2026, 3, 11), source="ecb_calendar")
        ]

        meetings = fetch_ecb_meetings()
        dates = [m.meeting_date for m in meetings]
        assert date(2025, 12, 1) in dates
        assert date(2026, 3, 11) in dates
