from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from lseg_toolkit.bloomberg.connection import (
    BLOOMBERG_INSTALL_HINT,
    BloombergError,
    BloombergSession,
    connection_diagnostics,
    format_bloomberg_error,
)
from lseg_toolkit.exceptions import ConfigurationError


def test_init_raises_configuration_error_when_blpapi_missing():
    with patch(
        "lseg_toolkit.bloomberg.connection.import_module",
        side_effect=ImportError("missing blpapi"),
    ):
        with pytest.raises(ConfigurationError):
            BloombergSession()


def test_reference_data_normalizes_rows_without_live_session():
    session = object.__new__(BloombergSession)
    session._blpapi = SimpleNamespace(Event=SimpleNamespace(RESPONSE=1))
    session._ref_data_service = SimpleNamespace(
        createRequest=lambda name: SimpleNamespace(append=lambda *args, **kwargs: None)
    )

    class FakeFieldData:
        def __init__(self, values):
            self.values = values

        def hasElement(self, name):
            return name in self.values

        def getElement(self, name):
            return SimpleNamespace(getValue=lambda: self.values[name])

    class FakeSecurity:
        def __init__(self):
            self.values = {"security": "GJGB10 Index"}
            self.field_data = FakeFieldData({"PX_LAST": 2.19, "NAME": "JGB 10Y"})

        def getElementAsString(self, name):
            return self.values[name]

        def hasElement(self, name):
            return name == "fieldData"

        def getElement(self, name):
            if name == "fieldData":
                return self.field_data
            raise KeyError(name)

    class FakeSecurityArray:
        def numValues(self):
            return 1

        def getValueAsElement(self, index):
            return FakeSecurity()

    class FakeMessage:
        def hasElement(self, name):
            return name == "securityData"

        def getElement(self, name):
            return FakeSecurityArray()

    class FakeEvent:
        def __iter__(self):
            return iter([FakeMessage()])

        def eventType(self):
            return 1

    session._session = SimpleNamespace(
        sendRequest=lambda request: None,
        nextEvent=lambda timeout: FakeEvent(),
    )

    df = session.get_reference_data(["GJGB10 Index"], ["PX_LAST", "NAME"])

    assert isinstance(df, pd.DataFrame)
    assert df.loc[0, "security"] == "GJGB10 Index"
    assert df.loc[0, "PX_LAST"] == 2.19
    assert df.loc[0, "NAME"] == "JGB 10Y"


def test_historical_data_normalizes_rows_without_live_session():
    session = object.__new__(BloombergSession)
    session._blpapi = SimpleNamespace(Event=SimpleNamespace(RESPONSE=1))

    class FakeRequest:
        def append(self, *args, **kwargs):
            return None

        def set(self, *args, **kwargs):
            return None

    session._ref_data_service = SimpleNamespace(
        createRequest=lambda name: FakeRequest()
    )

    class FakeRowElement:
        def hasElement(self, name):
            return name in {"date", "PX_LAST"}

        def getElementAsDatetime(self, name):
            return SimpleNamespace(date=lambda: date(2026, 3, 24))

        def getElement(self, name):
            return SimpleNamespace(getValue=lambda: 2.19)

    class FakeFieldData:
        def numValues(self):
            return 1

        def getValueAsElement(self, index):
            return FakeRowElement()

    class FakeSecurityData:
        def getElementAsString(self, name):
            return "GJGB10 Index"

        def hasElement(self, name):
            return name == "fieldData"

        def getElement(self, name):
            return FakeFieldData()

    class FakeMessage:
        def hasElement(self, name):
            return name == "securityData"

        def getElement(self, name):
            return FakeSecurityData()

    class FakeEvent:
        def __iter__(self):
            return iter([FakeMessage()])

        def eventType(self):
            return 1

    session._session = SimpleNamespace(
        sendRequest=lambda request: None,
        nextEvent=lambda timeout: FakeEvent(),
    )

    df = session.get_historical_data(
        ["GJGB10 Index"],
        ["PX_LAST"],
        start_date=date(2026, 3, 24),
        end_date=date(2026, 3, 24),
    )

    assert list(df.columns) == ["date", "security", "PX_LAST", "_security_error"]
    assert df.loc[0, "security"] == "GJGB10 Index"
    assert df.loc[0, "PX_LAST"] == 2.19


def test_reference_data_raises_on_top_level_response_error():
    session = object.__new__(BloombergSession)
    session.host = "localhost"
    session.port = 8194
    session._blpapi = SimpleNamespace(Event=SimpleNamespace(RESPONSE=1))
    session._ref_data_service = SimpleNamespace(
        createRequest=lambda name: SimpleNamespace(append=lambda *args, **kwargs: None)
    )

    class FakeValue:
        def __init__(self, value):
            self.value = value

        def getValue(self):
            return self.value

    class FakeResponseError:
        def __init__(self):
            self.values = {
                "source": "rsfrdsvc2",
                "code": -4002,
                "category": "LIMIT",
                "subcategory": "WORKFLOW_REVIEW_NEEDED",
                "message": "Workflow review needed. [nid:19533]",
            }

        def hasElement(self, name):
            return name in self.values

        def getElement(self, name):
            return FakeValue(self.values[name])

    class FakeMessage:
        def hasElement(self, name):
            return name == "responseError"

        def getElement(self, name):
            if name == "responseError":
                return FakeResponseError()
            raise KeyError(name)

    class FakeEvent:
        def __iter__(self):
            return iter([FakeMessage()])

        def eventType(self):
            return 1

    session._session = SimpleNamespace(
        sendRequest=lambda request: None,
        nextEvent=lambda timeout: FakeEvent(),
    )

    with pytest.raises(BloombergError, match="WORKFLOW_REVIEW_NEEDED"):
        session.get_reference_data(["EURUSD Curncy"], ["PX_LAST"])


def test_ensure_connected_raises_when_not_connected():
    session = object.__new__(BloombergSession)
    session._session = None
    session._ref_data_service = None

    with pytest.raises(BloombergError):
        session._ensure_connected()


def test_install_hint_mentions_uv_group():
    assert "uv sync --group bloomberg" in BLOOMBERG_INSTALL_HINT


def test_connection_diagnostics_include_port_check_hint():
    diagnostics = connection_diagnostics(host="localhost", port=8194)

    assert any("Bloomberg Terminal" in item for item in diagnostics)
    assert any("nc -z localhost 8194" in item for item in diagnostics)


def test_format_bloomberg_error_appends_diagnostics():
    message = format_bloomberg_error("Failed to start Bloomberg session.")

    assert "Failed to start Bloomberg session." in message
    assert "Bloomberg Terminal" in message
    assert "nc -z localhost 8194" in message


class Element:
    def __init__(self, value):
        self.value = value

    def hasElement(self, key):
        return key in self.value

    def getElement(self, key):
        return Element(self.value[key])

    def getValue(self):
        return self.value

    def getElementAsString(self, key):
        return self.value[key]

    def numValues(self):
        return len(self.value)

    def getValueAsElement(self, index):
        return Element(self.value[index])


class Event(list):
    def __init__(self, kind, *messages):
        self.kind = kind
        super().__init__(messages)

    def eventType(self):
        return self.kind


def message(data, correlation=1, name="Response"):
    msg = Element({"securityData": data})
    msg.correlationIds = lambda: [correlation]
    msg.messageType = lambda: name
    return msg


def fake_session(*events):
    api = MagicMock()
    api.Event = SimpleNamespace(
        RESPONSE=1, PARTIAL_RESPONSE=2, SESSION_STATUS=3, REQUEST_STATUS=4, TIMEOUT=5
    )
    with patch("lseg_toolkit.bloomberg.connection._import_blpapi", return_value=api):
        session = BloombergSession()
    session.connect()
    session._session.sendRequest.return_value = 1
    session._session.nextEvent.side_effect = events
    return session


def test_unrelated_final_response_does_not_end_request():
    session = fake_session(
        Event(1, message([{"security": "wrong"}], correlation=2)),
        Event(2, message([{"security": "A", "fieldData": {"PX_LAST": 1}}])),
        Event(1, message([{"security": "B", "fieldData": {"PX_LAST": 2}}])),
    )
    result = session.get_reference_data(["A", "B"], ["PX_LAST"])
    assert result["security"].tolist() == ["A", "B"]
    assert result["PX_LAST"].tolist() == [1, 2]


def test_deadline_is_shared_across_partial_and_timeout_events():
    session = fake_session(Event(2, message([])), Event(5))
    with patch(
        "lseg_toolkit.bloomberg.connection.monotonic", side_effect=[0, 0, 0.75, 1]
    ):
        with pytest.raises(BloombergError, match="timed out"):
            session.get_reference_data(["A"], ["PX_LAST"], timeout=1)
    assert [call.args[0] for call in session._session.nextEvent.call_args_list] == [
        1000,
        250,
    ]


@pytest.mark.parametrize(
    ("kind", "name"),
    [(3, "SessionTerminated"), (3, "SessionConnectionDown"), (4, "RequestFailure")],
)
def test_status_failure(kind, name):
    session = fake_session(Event(kind, message([], name=name)))
    with pytest.raises(BloombergError, match=name):
        session.get_historical_data(["A"], ["PX_LAST"], date(2025, 1, 1))


def test_open_service_exception_stops_session():
    api = MagicMock()
    raw = api.Session.return_value
    raw.openService.side_effect = RuntimeError("service unavailable")
    with patch("lseg_toolkit.bloomberg.connection._import_blpapi", return_value=api):
        session = BloombergSession()
    with pytest.raises(BloombergError, match="service unavailable"):
        session.connect()
    raw.stop.assert_called_once()
    assert session._session is None


@pytest.mark.parametrize("historical", [True, False])
def test_all_security_failures_raise_even_without_field_data(historical):
    data = {"security": "A", "securityError": {"message": "bad security"}}
    session = fake_session(Event(1, message(data if historical else [data])))
    with pytest.raises(BloombergError, match="bad security"):
        if historical:
            session.get_historical_data(["A"], ["PX_LAST"], date(2025, 1, 1))
        else:
            session.get_reference_data(["A"], ["PX_LAST"])


def test_field_exceptions_and_partial_errors_survive_empty_history():
    bad = {"security": "A", "securityError": {"message": "invalid"}}
    missing = {
        "security": "B",
        "fieldExceptions": [{"fieldId": "PX_LAST", "errorInfo": {"message": "denied"}}],
    }
    session = fake_session(Event(1, message(bad), message(missing)))
    result = session.get_historical_data(
        ["A", "B"], ["PX_LAST", "NAME"], date(2025, 1, 1)
    )
    assert result.empty
    assert list(result) == ["date", "security", "PX_LAST", "NAME", "_security_error"]
    assert result.attrs["security_errors"] == {"A": "invalid"}
    assert result.attrs["field_exceptions"] == {"B": {"PX_LAST": "denied"}}
    with pytest.raises(BloombergError, match="denied"):
        fake_session(Event(1, message([missing]))).get_reference_data(
            ["B"], ["PX_LAST"]
        )
