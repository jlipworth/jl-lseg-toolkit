"""Intraday bars are requested directly, one page per window and instrument."""

import threading
from types import SimpleNamespace

import pandas as pd
import pytest

from lseg_toolkit.exceptions import DataRetrievalError, ProviderUnavailableError
from lseg_toolkit.timeseries import _bars
from lseg_toolkit.timeseries import client as client_module
from lseg_toolkit.timeseries.client import ClientConfig, LSEGDataClient

START, END = "2026-01-05T00:00:00Z", "2026-01-06T23:59:59Z"
NOT_FOUND = {
    "universe": {"ric": "BAD="},
    "status": {
        "code": "TS.Intraday.UserRequestError.90001",
        "message": "The universe is not found.",
    },
}


def payload(rows, names=("BID", "ASK"), **extra):
    """Build a provider page, newest bar first."""
    return {
        "headers": [
            {"name": "DATE_TIME", "type": "string"},
            *({"name": name, "type": "number"} for name in names),
        ],
        "data": [list(row) for row in reversed(rows)],
        **extra,
    }


@pytest.fixture
def provider(monkeypatch):
    """Answer endpoint requests from ``answers`` and record what was asked."""
    state = SimpleNamespace(requests=[], answer=None, active=0, peak=0)
    lock = threading.Lock()

    class Definition:
        def __init__(self, url, path_parameters, query_parameters):
            self.request = SimpleNamespace(
                url=url, ric=path_parameters["ric"], **query_parameters
            )

        def get_data(self):
            with lock:
                state.requests.append(self.request)
                state.active += 1
                state.peak = max(state.peak, state.active)
            try:
                answer = state.answer(self.request)
            finally:
                with lock:
                    state.active -= 1
            if isinstance(answer, Exception):
                raise answer
            if isinstance(answer, int):
                return SimpleNamespace(
                    is_success=False,
                    errors=[SimpleNamespace(code=answer, message="refused")],
                    raw=SimpleNamespace(status_code=answer),
                    data=SimpleNamespace(raw={}),
                )
            return SimpleNamespace(
                is_success=True,
                errors=[],
                raw=SimpleNamespace(status_code=200),
                data=SimpleNamespace(raw=[answer]),
            )

    monkeypatch.setattr(_bars.endpoint_request, "Definition", Definition)
    monkeypatch.setattr(client_module, "SessionManager", lambda **_kw: _Session())
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)
    return state


class _Session:
    is_open = True

    def close_session(self):
        pass


@pytest.fixture
def client(provider):
    return LSEGDataClient(ClientConfig(rate_limit_delay=0))


def daily_bars(request):
    """One bar per day at the start of each day in the requested window."""
    days = pd.date_range(request.start, request.end, freq="D")
    return payload([(day.isoformat(), 1.5, 2.5) for day in days])


# --- One page ----------------------------------------------------------------


def test_page_is_parsed_oldest_first_with_numeric_columns(provider):
    provider.answer = lambda _r: payload(
        [("2026-01-05T00:00:00.000000000Z", 1.5, None), ("2026-01-05T01:00:00Z", 2, 3)]
    )
    frame = _bars.request_bars("EUR=", START, END, "hourly")
    assert frame.index.tolist() == [
        pd.Timestamp("2026-01-05 00:00"),
        pd.Timestamp("2026-01-05 01:00"),
    ]
    assert frame.BID.tolist() == [1.5, 2.0]
    assert frame.ASK.isna().tolist() == [True, False]
    request = provider.requests[0]
    assert "intraday-summaries" in request.url
    assert (request.ric, request.interval) == ("EUR=", "PT1H")
    assert (request.start, request.end) == (START, END)
    assert not hasattr(request, "fields")


@pytest.mark.parametrize(
    "value",
    [
        "2026-01-05",
        "2026-01-05T00:00:00",
        "2026-01-05T00:00:00+00:00",
        "2026-01-04T19:00:00-05:00",
    ],
)
def test_bounds_are_sent_as_utc(provider, value):
    """The endpoint refuses UTC offsets, and LSEG reads naive times as UTC."""
    provider.answer = lambda _r: payload([])
    _bars.request_bars("EUR=", value, END, "hourly")
    assert provider.requests[0].start == START


def test_requested_fields_are_sent_and_kept_in_order(provider):
    provider.answer = lambda _r: payload([("2026-01-05T00:00:00Z", 1, 2)])
    frame = _bars.request_bars("EUR=", START, END, "1min", ["ask", "BID"])
    assert provider.requests[0].fields == "ASK,BID,DATE_TIME"
    assert frame.columns.tolist() == ["ASK", "BID"]


@pytest.mark.parametrize(
    "answer",
    [
        {"headers": [], "data": [], "universe": {"ric": "EUR="}},
        payload([]),
    ],
)
def test_no_bars_is_an_empty_frame(provider, answer):
    provider.answer = lambda _r: answer
    assert _bars.request_bars("EUR=", START, END, "hourly").empty


@pytest.mark.parametrize(
    "answer",
    [NOT_FOUND, 400, 403, 404],
)
def test_rejected_request_is_never_mistaken_for_no_bars(provider, answer):
    """LSEG reports an unknown RIC inside a successful HTTP response."""
    provider.answer = lambda _r: answer
    with pytest.raises(DataRetrievalError) as caught:
        _bars.request_bars("BAD=", START, END, "hourly")
    assert not isinstance(caught.value, ProviderUnavailableError)


@pytest.mark.parametrize(
    "answer",
    [
        429,
        500,
        401,
        None,
        {"status": {"code": "TS.Intraday.ServerError.90100", "message": "busy"}},
    ],
)
def test_server_trouble_can_be_retried(provider, answer):
    provider.answer = lambda _r: answer
    with pytest.raises(ProviderUnavailableError):
        _bars.request_bars("EUR=", START, END, "hourly")


def test_unsupported_field_keeps_the_other_columns(provider, caplog):
    provider.answer = lambda _r: payload(
        [("2026-01-05T00:00:00Z", 1)],
        names=("BID",),
        status={"code": "TS.Intraday.UserRequestError.90006", "message": "no NOPE"},
    )
    frame = _bars.request_bars("EUR=", START, END, "hourly", ["BID", "NOPE"])
    assert frame.columns.tolist() == ["BID"]
    assert "no NOPE" in caplog.text


# --- Many pages --------------------------------------------------------------


@pytest.mark.parametrize(
    "interval,days,windows",
    [("1min", 30, 1), ("1min", 31, 2), ("hourly", 90, 1), ("hourly", 200, 3)],
)
def test_history_asks_for_one_page_per_window(
    provider, client, interval, days, windows
):
    provider.answer = daily_bars
    first = pd.Timestamp("2026-01-05", tz="UTC")
    last = first + pd.Timedelta(days=days) - pd.Timedelta(seconds=1)
    frame = client.get_history(
        "EUR=", first.isoformat(), last.isoformat(), interval=interval
    )
    assert len(provider.requests) == windows
    assert (
        frame.index.tolist()
        == pd.date_range(first, periods=days).tz_localize(None).tolist()
    )
    longest = max(
        pd.Timestamp(r.end) - pd.Timestamp(r.start) for r in provider.requests
    )
    assert longest < pd.Timedelta(days=30 if interval == "1min" else 90)


def test_pages_are_requested_concurrently(provider, client):
    barrier = threading.Barrier(4, timeout=5)

    def answer(request):
        barrier.wait()
        return daily_bars(request)

    provider.answer = answer
    client.get_history(["EUR=", "GBP="], "2026-01-05", "2026-02-20", interval="1min")
    assert provider.peak == 4


def test_batch_keeps_each_instrument_and_skips_empty_ones(provider, client):
    provider.answer = lambda r: payload([]) if r.ric == "GBP=" else daily_bars(r)
    frame = client.get_history(["EUR=", "GBP=", "JPY="], START, END, interval="hourly")
    assert frame.columns.tolist() == [
        ("EUR=", "BID"),
        ("EUR=", "ASK"),
        ("JPY=", "BID"),
        ("JPY=", "ASK"),
    ]
    assert len(frame) == 2


def test_unknown_ric_leaves_the_others_without_repeating_them(provider, client, caplog):
    provider.answer = lambda r: NOT_FOUND if r.ric == "BAD=" else daily_bars(r)
    frame = client.get_history(["EUR=", "BAD="], START, END, interval="hourly")
    assert set(frame.columns.get_level_values(0)) == {"EUR="}
    assert len(provider.requests) == 2
    assert "BAD=" in caplog.text
    with pytest.raises(DataRetrievalError, match="Permanent failure.*not found"):
        client.get_history("BAD=", START, END, interval="hourly")


def test_ric_rejected_in_one_window_does_not_return_part_of_its_history(
    provider, client
):
    def answer(request):
        late = pd.Timestamp(request.start) > pd.Timestamp("2026-03-01", tz="UTC")
        return NOT_FOUND if request.ric == "BAD=" and late else daily_bars(request)

    provider.answer = answer
    frame = client.get_history(
        ["EUR=", "BAD="], START, "2026-05-05T23:59:59Z", interval="hourly"
    )
    assert set(frame.columns.get_level_values(0)) == {"EUR="}


def test_retry_repeats_only_the_page_that_failed(provider, client):
    failures = iter([429])

    def answer(request):
        if request.ric == "GBP=" and (code := next(failures, None)):
            return code
        return daily_bars(request)

    provider.answer = answer
    frame = client.get_history(["EUR=", "GBP="], START, END, interval="hourly")
    assert set(frame.columns.get_level_values(0)) == {"EUR=", "GBP="}
    assert sorted(r.ric for r in provider.requests) == ["EUR=", "GBP=", "GBP="]


def test_exhausted_page_fails_the_whole_request(provider, client):
    provider.answer = lambda r: 503 if r.ric == "GBP=" else daily_bars(r)
    with pytest.raises(ProviderUnavailableError):
        client.get_history(["EUR=", "GBP="], START, END, interval="hourly")
    assert sum(r.ric == "GBP=" for r in provider.requests) == 3


def test_network_error_is_retried(provider, client):
    errors = iter([OSError("connection reset")])
    provider.answer = lambda r: next(errors, None) or daily_bars(r)
    assert len(client.get_history("EUR=", START, END, interval="hourly")) == 2


@pytest.mark.parametrize(
    "rics,fields", [("S)EUR.CUSTOM", None), ("EUR=", ["TR.BIDPRICE"])]
)
def test_other_content_still_uses_the_sdk(provider, client, monkeypatch, rics, fields):
    seen = []

    def history(**kwargs):
        seen.append(kwargs)
        return pd.DataFrame({"BID": [1.0]}, index=pd.to_datetime([START]))

    monkeypatch.setattr(client_module.rd, "get_history", history)
    client.get_history(rics, START, END, fields=fields, interval="hourly")
    assert len(seen) == 1
    assert not provider.requests
