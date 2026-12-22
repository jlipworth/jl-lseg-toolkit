"""Offline regression tests for the shared central-bank meeting code."""

import logging
import re
import sqlite3
import traceback
from contextlib import closing
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import httpx
import pytest
from psycopg.rows import dict_row

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries import boc, boe, ecb, fomc
from lseg_toolkit.timeseries._meetings import history, storage
from lseg_toolkit.timeseries._meetings.models import BaseMeeting, RateDecision

from .conftest import make_mock_conn

DAY = date(2026, 1, 1)
BANKS = [
    (boc, boc.BoCMeeting, "boc_calendar", "fetch_target_rate_history"),
    (boe, boe.BoEMeeting, "boe_calendar", "fetch_boe_bank_rate_history"),
    (ecb, ecb.ECBMeeting, "ecb_calendar", "fetch_dfr_history"),
    (fomc, fomc.FOMCMeeting, "fedtools", "fetch_fed_funds_rate_history"),
]


@pytest.mark.parametrize("bank,model,source,provider", BANKS)
def test_bank_exports_and_defaults(bank, model, source, provider):
    name = bank.__name__.split(".")[-1]
    assert {
        model.__name__,
        "RateDecision",
        provider,
        "get_meeting_count",
        f"fetch_{name}_meetings",
        f"fetch_future_{name}_meetings",
        f"parse_future_{name}_meetings",
        f"get_{name}_meetings",
        f"upsert_{name}_meeting",
        f"upsert_{name}_meetings",
        f"sync_{name}_meetings",
    } <= set(bank.__all__)
    assert all(hasattr(bank, symbol) for symbol in bank.__all__)
    assert bank.RateDecision is RateDecision
    meeting = model(meeting_date=DAY)
    assert isinstance(meeting, BaseMeeting)
    assert len(model.model_fields) == 15
    assert meeting.source == source
    assert meeting.has_presser == (bank is ecb)


@pytest.mark.parametrize("bank,model,source,provider", BANKS)
def test_calendar_only_fallback_when_history_unavailable(
    bank, model, source, provider, monkeypatch
):
    name = bank.__name__.split(".")[-1]
    error = (
        httpx.ConnectError("Rate service unavailable")
        if bank in (boc, boe)
        else ValueError("FRED_API_KEY environment variable not set")
    )
    monkeypatch.setattr(bank.fetcher, provider, MagicMock(side_effect=error))
    day = {
        boc: date(2026, 4, 16),
        boe: date(2026, 3, 20),
        ecb: date(2026, 3, 11),
        fomc: date(2025, 1, 29),
    }[bank]
    if bank is fomc:
        monkeypatch.setattr(
            bank.fetcher, "fetch_fomc_dates_from_fedtools", lambda: [day]
        )
        future = []
    else:
        future = [model(meeting_date=day, source=source)]
    monkeypatch.setattr(bank.fetcher, f"fetch_future_{name}_meetings", lambda: future)
    (meeting,) = getattr(bank, f"fetch_{name}_meetings")(
        allow_missing_rate_history=True
    )
    assert meeting.meeting_date == day
    assert meeting.rate_upper is meeting.rate_lower is None


@pytest.mark.parametrize("bank,provider", [(b, p) for b, _, _, p in BANKS])
def test_strict_rejects_empty_history(bank, provider, monkeypatch):
    if bank is fomc:
        monkeypatch.setattr(
            bank.fetcher, "fetch_fomc_dates_from_fedtools", lambda: [DAY]
        )
    name = bank.__name__.split(".")[-1]
    monkeypatch.setattr(bank.fetcher, f"fetch_future_{name}_meetings", list)
    monkeypatch.setattr(
        bank.fetcher, provider, lambda *_args: [] if bank is fomc else {}
    )
    with pytest.raises(DataRetrievalError, match="Empty"):
        getattr(bank, f"fetch_{name}_meetings")(allow_missing_rate_history=False)


@pytest.mark.parametrize("bank,model,source", [row[:3] for row in BANKS])
def test_upsert_partial_then_explicit_zeroes(bank, model, source):
    """Exercise the actual conflict clause in memory, adapting only parameter syntax."""
    name = bank.__name__.split(".")[-1]
    table = f"{name}_meetings"
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("NOW", 0, lambda: "now")
        db.row_factory = sqlite3.Row
        columns = ", ".join(BaseMeeting.model_fields)
        db.execute(
            f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, {columns}, "
            "updated_at, UNIQUE(meeting_date))"
        )
        statement = storage._upsert(table, True).as_string()
        statement = re.sub(r"%\((\w+)\)s", r":\1", statement)

        def save(**kwargs):
            params = storage._params(model(meeting_date=DAY, **kwargs))
            params["meeting_date"] = DAY.isoformat()
            assert db.execute(statement, params).fetchone()["id"] == 1
            return dict(db.execute(f"SELECT * FROM {table}").fetchone())

        save(source=source)
        populated = save(
            source="history",
            rate_upper=4.5,
            rate_lower=4.25,
            decision="hike",
            rate_change_bps=25,
            dissent_count=2,
            vote_for=8,
            vote_against=2,
            statement_url="statement",
            minutes_url="minutes",
            has_sep=True,
            has_presser=True,
            is_scheduled=False,
        )
        assert populated["source"] == "history"
        assert save(source="fed_calendar" if bank is fomc else source) == populated
        assert save(source="history", rate_upper=4.5, rate_lower=4.25) == populated
        for bound in ("rate_upper", "rate_lower"):
            save(
                source="history",
                rate_lower=4.0,
                rate_upper=4.25,
                decision="cut",
                rate_change_bps=-25,
            )
            revised = save(source="history", **{bound: 4.125})
            assert revised[bound] == 4.125
            assert revised["decision"] is revised["rate_change_bps"] is None
        row = save(
            rate_upper=0.0,
            rate_lower=0.0,
            rate_change_bps=0,
            decision="hold",
            has_sep=False,
            vote_against=0,
            dissent_count=0,
            source="manual",
        )
        assert row["rate_upper"] == row["rate_lower"] == row["rate_change_bps"] == 0
        assert row["vote_against"] == row["dissent_count"] == row["has_sep"] == 0
        assert row["decision"] == "hold"
        refreshed = save(source=source, rate_upper=5.0, has_sep=True)
        assert refreshed["source"] == "manual"
        assert refreshed["rate_upper"] == refreshed["has_sep"] == 0
        assert save(source="manual", rate_upper=5.0)["rate_upper"] == 5.0


@pytest.mark.parametrize("bank,model,source", [row[:3] for row in BANKS])
def test_bulk_uses_one_cursor_and_transaction(bank, model, source, mock_db):
    conn, cur = mock_db
    name = bank.__name__.split(".")[-1]
    upsert = getattr(bank, f"upsert_{name}_meetings")
    assert upsert(conn, []) == 0
    conn.cursor.assert_not_called()
    assert (
        upsert(
            conn, [model(meeting_date=DAY), model(meeting_date=DAY + timedelta(days=1))]
        )
        == 2
    )
    conn.transaction.assert_called_once_with()
    conn.cursor.assert_called_once()
    cur.executemany.assert_called_once()
    query, params = cur.executemany.call_args.args
    assert "RETURNING" not in query.as_string()
    assert [p["source"] for p in params] == [source, source]
    cur.fetchone.assert_not_called()
    conn.commit.assert_not_called()


def test_single_upsert_and_filtered_query():
    conn, cur = make_mock_conn(fetchone={"id": 42})
    assert fomc.upsert_fomc_meeting(conn, fomc.FOMCMeeting(meeting_date=DAY)) == 42
    conn.cursor.assert_called_once_with(row_factory=dict_row)
    assert "RETURNING id" in cur.execute.call_args.args[0].as_string()
    fomc.get_fomc_meetings(conn, DAY, DAY, "hold")
    query, params = cur.execute.call_args.args
    assert params == {"start_date": DAY, "end_date": DAY, "decision": "hold"}
    assert (
        "meeting_date >= %(start_date)s AND meeting_date <= %(end_date)s "
        "AND decision = %(decision)s" in query.as_string()
    )
    assert "ORDER BY meeting_date DESC" in query.as_string()
    with pytest.raises(ValueError):
        storage.get_count(conn, "other_table")


BUILDERS = [
    boc.fetcher.build_boc_meetings_from_dates,
    boe.fetcher.build_boe_meetings_from_dates,
    ecb.fetcher.build_ecb_meetings_from_dates,
]


@pytest.mark.parametrize("build", BUILDERS)
def test_build_assigns_cut_then_hold(build):
    dates = [date(2026, 1, 30), date(2026, 3, 13), date(2026, 4, 24)]
    rates = dict(zip(dates, [4.0, 3.75, 3.75], strict=True))
    first, cut, hold = build(dates, rates)
    assert first.decision is None
    assert cut.decision == RateDecision.CUT
    assert cut.rate_change_bps == -25
    assert hold.decision == RateDecision.HOLD


@pytest.mark.parametrize("build", BUILDERS)
def test_alignment_bounded_by_delay_and_next_meeting(build):
    a, b, c, d, e = [DAY + timedelta(days=i) for i in (0, 10, 12, 30, 50)]
    rates = {e + timedelta(days=8): 6.0, d: 4.25, c: 4.0, a + timedelta(days=2): 3.5}
    meetings = build([b, c, d, a, c, e], rates)
    assert [m.meeting_date for m in meetings] == [a, b, c, d, e]
    assert [m.rate_upper for m in meetings] == [3.5, None, 4.0, 4.25, None]
    assert [m.rate_change_bps for m in meetings] == [None, None, None, 25, None]
    assert [m.decision for m in meetings] == [None, None, None, RateDecision.HIKE, None]


def test_fomc_incomplete_bounds_and_duplicate_dates():
    later = DAY + timedelta(days=2)
    first, second = fomc.fetcher.build_fomc_meetings(
        [later, DAY, later],
        [
            {"date": later + timedelta(days=1), "upper": 4.5, "lower": 4.25},
            {"date": DAY + timedelta(days=1), "upper": 4.0},
        ],
    )
    assert first.rate_lower is first.rate_upper is second.decision is None
    assert (second.rate_lower, second.rate_upper) == (4.25, 4.5)


def test_fomc_decision_uses_the_rate_effective_the_next_day():
    """FRED: 2024-09-18 is still 5.50; the 50 bp cut appears on 2024-09-19."""
    history = {
        date(2024, 7, 31): 5.5,
        date(2024, 8, 1): 5.5,
        date(2024, 9, 18): 5.5,
        date(2024, 9, 19): 5.0,
        date(2024, 11, 7): 5.0,
        date(2024, 11, 8): 4.75,
    }
    rows = [{"date": d, "upper": u, "lower": u - 0.25} for d, u in history.items()]
    july, september, november = fomc.fetcher.build_fomc_meetings(
        [date(2024, 7, 31), date(2024, 9, 18), date(2024, 11, 7)], rows
    )
    assert july.rate_upper == 5.5
    assert (september.decision, september.rate_change_bps) == (RateDecision.CUT, -50)
    assert (november.decision, november.rate_change_bps) == (RateDecision.CUT, -25)


def test_fomc_decision_is_unknown_until_the_new_rate_is_published():
    rows = [{"date": DAY, "upper": 5.5, "lower": 5.25}]
    (meeting,) = fomc.fetcher.build_fomc_meetings([DAY], rows)
    assert meeting.rate_upper is None and meeting.decision is None


def test_history_takes_precedence():
    record = boc.BoCMeeting(meeting_date=DAY, rate_upper=0)
    earlier = boc.BoCMeeting(meeting_date=DAY - timedelta(days=10))
    assert history.merge_meetings(
        [record], [boc.BoCMeeting(meeting_date=DAY), earlier]
    ) == [earlier, record]


@pytest.mark.parametrize(
    "fetch", [ecb.fetch_dfr_history, fomc.fetch_fed_funds_rate_history]
)
@pytest.mark.parametrize("status", [200, 403, None])
def test_fred_transport_redaction_and_reuse(fetch, status, caplog):
    key = "private-test-token"
    calls = []

    def respond(request):
        assert request.url.params["api_key"] == key
        series = request.url.params["series_id"]
        calls.append(series)
        if status is None:
            raise httpx.ConnectError(str(request.url))
        rows = [{"date": DAY.isoformat(), "value": "0"}]
        if series == "DFEDTARU":
            rows.append({"date": "2026-02-01", "value": "1"})
        return httpx.Response(status, json={"observations": rows})

    caplog.set_level(logging.DEBUG)
    client = httpx.Client(transport=httpx.MockTransport(respond))
    with patch.object(httpx, "Client", return_value=client) as factory:
        if status == 200:
            result = fetch(key)
            if fetch is ecb.fetch_dfr_history:
                assert result == {DAY: 0.0}
            else:
                assert result == [{"date": DAY, "upper": 0.0, "lower": 0.0}]
                assert calls == ["DFEDTARU", "DFEDTARL"]
        else:
            with pytest.raises(DataRetrievalError) as error:
                fetch(key)
            trace = "".join(traceback.format_exception(error.value))
            assert key not in trace and "api_key=" not in trace
            if status == 403:
                assert "403" in str(error.value)
        factory.assert_called_once()
    assert client.is_closed
    assert key not in caplog.text and "api_key=" not in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"observations": None},
        {"observations": [{"date": "bad", "value": "1"}]},
        {"observations": [{"date": DAY.isoformat(), "value": "invalid"}]},
    ],
)
def test_malformed_fred_is_not_missing_key(payload, caplog):
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=payload))
    )
    with (
        patch.object(httpx, "Client", return_value=client),
        pytest.raises(DataRetrievalError, match="Malformed"),
    ):
        ecb.fetch_ecb_meetings("key", allow_missing_rate_history=True)
    assert "unavailable" not in caplog.text


@pytest.mark.parametrize(
    "bank,provider",
    [
        (boc, "fetch_target_rate_history"),
        (boe, "fetch_boe_bank_rate_history"),
        (ecb, "fetch_dfr_history"),
    ],
)
def test_unexpected_errors_propagate(bank, provider):
    name = bank.__name__.split(".")[-1]
    error = ValueError if bank is ecb else RuntimeError
    with (
        patch.object(bank.fetcher, provider, side_effect=error("unexpected")),
        pytest.raises(error, match="unexpected"),
    ):
        getattr(bank, f"fetch_{name}_meetings")()


@pytest.mark.parametrize("status", [200, 503])
def test_valet_data_and_http_failures(status):
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(status, json={"observations": [None]})
        )
    )
    with (
        patch.object(httpx, "Client", return_value=client),
        pytest.raises(DataRetrievalError),
    ):
        boc.fetch_boc_meetings(allow_missing_rate_history=False)
    assert client.is_closed


def test_fomc_strict_fetch_and_permissive_sync(monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    monkeypatch.setattr(fomc.fetcher, "fetch_fomc_dates_from_fedtools", lambda: [DAY])
    monkeypatch.setattr(fomc.fetcher, "fetch_future_fomc_meetings", list)
    with pytest.raises(ValueError, match="FRED_API_KEY"):
        fomc.fetch_all_fomc_meetings()
    with pytest.raises(ValueError, match="FRED_API_KEY"):
        fomc.fetch_fomc_meetings()
    assert fomc.sync_fomc_meetings(MagicMock()) == 1
