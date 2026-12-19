"""
Bloomberg Desktop API connection helpers.
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date, datetime
from importlib import import_module
from math import isfinite
from time import monotonic
from typing import TYPE_CHECKING, Any

import pandas as pd

from lseg_toolkit.exceptions import ConfigurationError, DataRetrievalError

from .normalize import normalize_historical_rows, normalize_reference_rows

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence


REF_DATA_SERVICE = "//blp/refdata"
BLOOMBERG_INSTALL_HINT = "Install Bloomberg support with `uv sync --group bloomberg`."


class BloombergError(DataRetrievalError):
    """Bloomberg Desktop API error."""


def _import_blpapi():
    try:
        return import_module("blpapi")
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise ConfigurationError(
            f"blpapi is not installed. {BLOOMBERG_INSTALL_HINT}"
        ) from exc


def connection_diagnostics(host: str = "localhost", port: int = 8194) -> list[str]:
    """Return actionable Bloomberg runtime diagnostics."""
    return [
        "Ensure Bloomberg Terminal is running and logged in on the host machine.",
        f"Verify Bloomberg Desktop API connectivity on {host}:{port}.",
        f"WSL users can test the port with `nc -z {host} {port}` and may need mirrored networking enabled.",
    ]


def format_bloomberg_error(
    message: str,
    host: str = "localhost",
    port: int = 8194,
) -> str:
    """Append actionable diagnostics to a Bloomberg runtime error message."""
    diagnostics = connection_diagnostics(host=host, port=port)
    details = "\n".join(f"- {line}" for line in diagnostics)
    return f"{message}\n{details}"


class BloombergSession:
    """Minimal Bloomberg Desktop API session wrapper."""

    def __init__(
        self, host: str = "localhost", port: int = 8194, timeout: float = 30.0
    ) -> None:
        self.timeout = timeout
        self.host = host
        self.port = port
        self._blpapi = _import_blpapi()
        self._session: Any = None
        self._ref_data_service: Any = None

    def connect(self) -> None:
        if self._session is not None:
            return
        options = self._blpapi.SessionOptions()
        options.setServerHost(self.host)
        options.setServerPort(self.port)

        self._session = self._blpapi.Session(options)
        try:
            if not self._session.start():
                raise BloombergError(
                    f"Failed to start Bloomberg session on {self.host}:{self.port}."
                )
            if not self._session.openService(REF_DATA_SERVICE):
                raise BloombergError(
                    f"Failed to open Bloomberg service {REF_DATA_SERVICE}."
                )
            self._ref_data_service = self._session.getService(REF_DATA_SERVICE)
        except Exception as exc:
            self.disconnect()
            raise BloombergError(
                format_bloomberg_error(str(exc), self.host, self.port)
            ) from exc

    def disconnect(self) -> None:
        session = self._session
        self._session = None
        self._ref_data_service = None
        if session is not None:
            session.stop()

    def __enter__(self) -> BloombergSession:
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.disconnect()

    def _ensure_connected(self) -> None:
        if self._session is None or self._ref_data_service is None:
            raise BloombergError("Bloomberg session is not connected.")

    @staticmethod
    def _element_value(element: Any, name: str) -> Any | None:
        if not element.hasElement(name):
            return None

        child = element.getElement(name)
        return child.getValue()

    def _raise_response_error(self, msg: Any) -> None:
        if not msg.hasElement("responseError"):
            return

        error = msg.getElement("responseError")
        details: list[str] = []
        for field in ("source", "code", "category", "subcategory", "message"):
            value = self._element_value(error, field)
            if value is not None:
                details.append(f"{field}={value}")

        detail_text = (
            ", ".join(details) if details else "unknown Bloomberg responseError"
        )
        raise BloombergError(
            format_bloomberg_error(
                f"Bloomberg request failed: {detail_text}",
                host=getattr(self, "host", "localhost"),
                port=getattr(self, "port", 8194),
            )
        )

    def _messages(self, request: Any, timeout: float | None) -> Iterator[Any]:
        """Yield only this request's messages, with one deadline across all events."""
        if timeout is None:
            timeout = getattr(self, "timeout", 30.0)
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("Bloomberg timeout must be finite and positive")
        deadline = monotonic() + timeout
        events = self._blpapi.Event
        try:
            correlation = self._session.sendRequest(request)
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise BloombergError(
                        f"Bloomberg request timed out after {timeout:g}s"
                    )
                event = self._session.nextEvent(max(1, int(min(remaining, 5) * 1000)))
                kind = event.eventType()
                matched = False
                for msg in event:
                    if kind == getattr(events, "SESSION_STATUS", None):
                        if str(msg.messageType()) in {
                            "SessionTerminated",
                            "SessionStartupFailure",
                            "SessionConnectionDown",
                        }:
                            raise BloombergError(
                                f"Bloomberg session failed: {msg.messageType()} {msg}"
                            )
                        continue
                    if (
                        correlation is not None
                        and correlation not in msg.correlationIds()
                    ):
                        continue
                    if kind == getattr(events, "REQUEST_STATUS", None):
                        raise BloombergError(
                            f"Bloomberg request failed: {msg.messageType()} {msg}"
                        )
                    if kind not in (
                        events.RESPONSE,
                        getattr(events, "PARTIAL_RESPONSE", None),
                    ):
                        continue
                    matched = True
                    self._raise_response_error(msg)
                    yield msg
                if matched and kind == events.RESPONSE:
                    return
        except BloombergError:
            raise
        except Exception as exc:
            raise BloombergError(f"Bloomberg request failed: {exc}") from exc

    def _request(
        self, name: str, securities: Sequence[str], fields: Sequence[str]
    ) -> Any:
        self._ensure_connected()
        request = self._ref_data_service.createRequest(name)
        for security in securities:
            request.append("securities", security)
        for field in fields:
            request.append("fields", field)
        return request

    @staticmethod
    def _elements(array: Any) -> Iterator[Any]:
        for index in range(array.numValues()):
            yield array.getValueAsElement(index)

    def _collect(
        self,
        request: Any,
        securities: Sequence[str],
        fields: Sequence[str],
        timeout: float | None,
        *,
        historical: bool,
    ) -> pd.DataFrame:
        rows: list[dict[str, Any]] = []
        security_errors: dict[str, str] = {}
        field_exceptions: dict[str, dict[str, str]] = {}
        for msg in self._messages(request, timeout):
            if not msg.hasElement("securityData"):
                continue
            data = msg.getElement("securityData")
            for security in [data] if historical else self._elements(data):
                ticker = security.getElementAsString("security")
                if security.hasElement("securityError"):
                    security_errors[ticker] = security.getElement(
                        "securityError"
                    ).getElementAsString("message")
                if security.hasElement("fieldExceptions"):
                    for exception in self._elements(
                        security.getElement("fieldExceptions")
                    ):
                        field_id = exception.getElementAsString("fieldId")
                        detail = exception.getElement("errorInfo").getElementAsString(
                            "message"
                        )
                        field_exceptions.setdefault(ticker, {})[field_id] = detail

                base = {
                    "security": ticker,
                    "_security_error": security_errors.get(ticker),
                }
                if not security.hasElement("fieldData"):
                    if not historical:
                        rows.append(base)
                    continue
                field_data = security.getElement("fieldData")
                for item in self._elements(field_data) if historical else [field_data]:
                    row: dict[str, Any] = dict(base)
                    if historical:
                        value = item.getElementAsDatetime("date")
                        row["date"] = (
                            value
                            if isinstance(value, date)
                            and not isinstance(value, datetime)
                            else value.date()
                        )
                    for field in fields:
                        row[field] = self._element_value(item, field)
                    rows.append(row)

        failed = set(security_errors)
        failed.update(
            ticker
            for ticker, errors in field_exceptions.items()
            if fields and set(fields).issubset(errors)
        )
        if securities and set(securities).issubset(failed):
            raise BloombergError(
                f"All Bloomberg securities failed: {security_errors}, field exceptions: {field_exceptions}"
            )
        normalize = (
            normalize_historical_rows if historical else normalize_reference_rows
        )
        result = normalize(rows, fields)
        result.attrs.update(
            security_errors=security_errors, field_exceptions=field_exceptions
        )
        return result

    def get_reference_data(
        self,
        securities: Sequence[str],
        fields: Sequence[str],
        *,
        timeout: float | None = None,
    ) -> pd.DataFrame:
        """Fetch normalized reference data, with provider errors in frame attrs."""
        request = self._request("ReferenceDataRequest", securities, fields)
        return self._collect(request, securities, fields, timeout, historical=False)

    def get_historical_data(
        self,
        securities: Sequence[str],
        fields: Sequence[str],
        start_date: date,
        end_date: date | None = None,
        periodicity: str = "DAILY",
        *,
        timeout: float | None = None,
    ) -> pd.DataFrame:
        """Fetch normalized historical data, with provider errors in frame attrs."""
        request = self._request("HistoricalDataRequest", securities, fields)
        request.set("startDate", start_date.strftime("%Y%m%d"))
        request.set("endDate", (end_date or date.today()).strftime("%Y%m%d"))
        request.set("periodicitySelection", periodicity)
        return self._collect(request, securities, fields, timeout, historical=True)


def _fetch_dataset(
    session: BloombergSession | None,
    securities: Sequence[str],
    fields: Sequence[str],
    *,
    start_date: date | None = None,
    end_date: date | None = None,
) -> pd.DataFrame:
    """Fetch a snapshot or historical prices without closing borrowed sessions."""
    with BloombergSession() if session is None else nullcontext(session) as client:
        if start_date is None:
            return client.get_reference_data(securities, fields)
        return client.get_historical_data(
            securities, ["PX_LAST"], start_date=start_date, end_date=end_date
        )
