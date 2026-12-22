from datetime import date
from unittest.mock import MagicMock, patch

import httpx
import pytest

from lseg_toolkit.bonds.treasury_api import (
    TreasuryNote,
    fetch_all_notes,
    get_deliverable_basket,
)
from lseg_toolkit.exceptions import DataRetrievalError


@pytest.fixture(autouse=True)
def clear_cache():
    fetch_all_notes.cache_clear()
    yield
    fetch_all_notes.cache_clear()


ROW = {
    "cusip": "A",
    "issue_date": "2020-02-15",
    "maturity_date": "2030-02-15",
    "auction_date": "2020-02-10",
    "int_rate": "2",
}


def response(payload):
    result = MagicMock()
    result.json.return_value = payload
    return result


def page(rows, count=2):
    return response({"data": rows, "meta": {"total-count": count}})


def test_complete_pages_reuse_session_and_count_skipped_rows():
    with patch("httpx.Client") as factory:
        session = factory.return_value.__enter__.return_value
        session.get.side_effect = [page([dict(ROW, int_rate="null")]), page([ROW])]
        notes = fetch_all_notes()
        assert len(notes) == 1
        notes.clear()
        assert fetch_all_notes()[0].cusip == "A"
        assert [
            c.kwargs["params"]["page[number]"] for c in session.get.call_args_list
        ] == [1, 2]
        factory.assert_called_once()
        factory.return_value.__exit__.assert_called_once()


def test_every_auction_fits_in_one_request():
    """The API holds about 2,100 note auctions and allows 10,000 rows a page."""
    with patch("httpx.Client") as factory:
        session = factory.return_value.__enter__.return_value
        session.get.side_effect = [page([ROW], 1)]
        fetch_all_notes()
        assert session.get.call_args.kwargs["params"]["page[size]"] == 10_000


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("timed out"),
        response(None),
        response([]),
        response({"meta": {}, "data": []}),
        page([]),
        page([ROW], 3),
        page([ROW]),  # repeated page must not satisfy total-count
        page([None]),
    ],
)
def test_no_partial_result_cached(failure):
    with patch("httpx.Client") as factory:
        session = factory.return_value.__enter__.return_value
        session.get.side_effect = [page([ROW]), failure, page([ROW], 1)]
        with pytest.raises(DataRetrievalError):
            fetch_all_notes()
        assert len(fetch_all_notes()) == 1
        assert session.get.call_count == 3


def test_http_status_error_is_reported_with_page_number():
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    with httpx.Client(transport=transport) as session:
        with pytest.raises(DataRetrievalError, match="Treasury page 1 failed") as error:
            fetch_all_notes(session=session)
        assert isinstance(error.value.__cause__, httpx.HTTPStatusError)
        assert not session.is_closed


def test_injected_session_and_invalid_root():
    session = MagicMock()
    session.get.return_value = page([], 0)
    with patch("httpx.Client") as factory:
        assert fetch_all_notes(session=session) == []
        assert get_deliverable_basket("BAD", date(2020, 1, 1)) == []
        factory.assert_not_called()


def note(issue, maturity, cusip="A"):
    return TreasuryNote(
        cusip,
        2,
        date.fromisoformat(issue),
        date.fromisoformat(maturity),
        date.fromisoformat(issue),
        "",
    )


def test_reopenings_and_leap_years():
    original = note("2020-02-15", "2030-02-15")
    reopening = note("2020-05-15", "2030-02-15")
    longer = note("2019-12-15", "2030-02-15")
    delivery = date(2020, 9, 15)
    for root in ["TY", "ZN", "TN"]:
        assert get_deliverable_basket(root, delivery, [reopening, original]) == [
            original
        ]
        assert get_deliverable_basket(root, delivery, [reopening, longer]) == []
    assert get_deliverable_basket("TN", delivery, [reopening]) == []
    assert get_deliverable_basket("TN", date(2020, 9, 16), [original]) == []


@pytest.mark.parametrize(
    ("root", "issue", "maturity"),
    [
        ("ZT", "2023-10-31", "2025-10-31"),
        ("FV", "2023-01-31", "2028-03-31"),
        ("TY", "2020-07-31", "2030-07-31"),
    ],
)
def test_calendar_minimum(root, issue, maturity):
    bond = note(issue, maturity)
    assert get_deliverable_basket(root, date(2024, 1, 31), [bond]) == [bond]
    assert get_deliverable_basket(root, date(2024, 2, 1), [bond]) == []


def test_overlapping_pages_fail_without_caching_and_reopenings_are_distinct():
    reopening = dict(ROW, issue_date="2020-05-15", auction_date="2020-05-10")
    other = dict(ROW, cusip="B")
    with patch("httpx.Client") as factory:
        session = factory.return_value.__enter__.return_value
        session.get.side_effect = [
            page([ROW, other], 4),
            page([other, reopening], 4),
            page([ROW]),
            page([reopening]),
        ]
        with pytest.raises(DataRetrievalError, match="Repeated Treasury record"):
            fetch_all_notes()
        assert [note.issue_date for note in fetch_all_notes()] == [
            date(2020, 2, 15),
            date(2020, 5, 15),
        ]
        assert session.get.call_count == 4


def test_legacy_requests_session_timeout_raises_data_retrieval_error():
    requests = pytest.importorskip("requests")
    session = requests.Session()
    session.get = MagicMock(side_effect=requests.Timeout("timeout"))

    with pytest.raises(DataRetrievalError, match="Treasury page 1 failed: timeout"):
        fetch_all_notes(session=session)
