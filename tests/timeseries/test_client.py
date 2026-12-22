"""
Unit tests for the LSEGDataClient.

Tests batching, retry logic, validation, and error handling.
These tests use mocks and don't require LSEG Workspace.
"""

from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from lseg_toolkit.exceptions import DataRetrievalError, DataValidationError
from lseg_toolkit.timeseries.client import (
    ClientConfig,
    LSEGDataClient,
    get_client,
    reset_client,
)


@pytest.fixture(autouse=True)
def mock_session_lifecycle():
    # Mock the actual session boundary as well as the data methods. Patching
    # client.rd alone does not patch client.session.rd and could contact Workspace.
    with patch("lseg_toolkit.timeseries.client.SessionManager"):
        reset_client()
        yield
        reset_client()


class TestClientConfig:
    """Test ClientConfig defaults and customization."""

    def test_default_values(self):
        """Default config should have sensible values."""
        config = ClientConfig()

        assert config.max_retries == 3
        assert config.retry_delay == 1.0
        assert config.rate_limit_delay == 0.05  # Reduced for faster batching
        assert config.max_rics_per_request == 100
        assert config.validate_inputs is True

    def test_custom_values(self):
        """Config should accept custom values."""
        config = ClientConfig(
            max_retries=5,
            retry_delay=2.0,
            max_rics_per_request=100,
        )

        assert config.max_retries == 5
        assert config.retry_delay == 2.0
        assert config.max_rics_per_request == 100


class TestLSEGDataClientValidation:
    """Test input validation."""

    def test_validate_date_range_valid(self):
        """Valid date range should pass."""
        client = LSEGDataClient()
        # Should not raise
        client._validate_date_range("2024-01-01", "2024-12-31")

    def test_validate_date_range_invalid_format(self):
        """Invalid date format should raise DataValidationError."""
        client = LSEGDataClient()

        with pytest.raises(DataValidationError) as exc_info:
            client._validate_date_range("01-01-2024", "2024-12-31")

        assert "Invalid date format" in str(exc_info.value)

    def test_validate_date_range_start_after_end(self):
        """Start date after end date should raise DataValidationError."""
        client = LSEGDataClient()

        with pytest.raises(DataValidationError) as exc_info:
            client._validate_date_range("2024-12-31", "2024-01-01")

        assert "cannot be after" in str(exc_info.value)

    def test_validate_interval_valid(self):
        """Valid intervals should pass."""
        client = LSEGDataClient()
        # Should not raise
        client._validate_interval("daily")
        client._validate_interval("hourly")
        client._validate_interval("5min")

    def test_validate_interval_invalid(self):
        """Invalid interval should raise DataValidationError."""
        client = LSEGDataClient()

        with pytest.raises(DataValidationError) as exc_info:
            client._validate_interval("invalid_interval")

        assert "Invalid interval" in str(exc_info.value)


class TestRetryLogic:
    """Test retry with exponential backoff."""

    def test_retry_succeeds_on_first_try(self):
        """Successful call should return immediately."""
        client = LSEGDataClient()

        mock_func = MagicMock(return_value="success")
        result = client._retry_with_backoff(mock_func, "test operation")

        assert result == "success"
        assert mock_func.call_count == 1

    def test_retry_succeeds_after_transient_failure(self):
        """Should retry on transient errors."""
        config = ClientConfig(max_retries=3, retry_delay=0.01)
        client = LSEGDataClient(config)

        # Fail twice, then succeed
        mock_func = MagicMock(
            side_effect=[Exception("timeout"), Exception("timeout"), "success"]
        )
        result = client._retry_with_backoff(mock_func, "test operation")

        assert result == "success"
        assert mock_func.call_count == 3

    def test_retry_fails_after_max_attempts(self):
        """Should raise after max retries exhausted."""
        config = ClientConfig(max_retries=3, retry_delay=0.01)
        client = LSEGDataClient(config)

        mock_func = MagicMock(side_effect=Exception("persistent error"))

        with pytest.raises(DataRetrievalError) as exc_info:
            client._retry_with_backoff(mock_func, "test operation")

        assert "after 3 attempts" in str(exc_info.value)
        assert mock_func.call_count == 3

    def test_permanent_failure_no_retry(self):
        """Permanent errors should not retry."""
        config = ClientConfig(max_retries=3, retry_delay=0.01)
        client = LSEGDataClient(config)

        # Access denied is a permanent error
        mock_func = MagicMock(side_effect=Exception("Access denied"))

        with pytest.raises(DataRetrievalError) as exc_info:
            client._retry_with_backoff(mock_func, "test operation")

        assert "Permanent failure" in str(exc_info.value)
        assert mock_func.call_count == 1  # No retry


class TestBatching:
    """Test RIC batching for large requests."""

    @patch("lseg_toolkit.timeseries.client.rd")
    def test_single_batch_no_splitting(self, mock_rd):
        """Small RIC list should use single request."""
        mock_rd.get_history.return_value = pd.DataFrame({"close": [100.0]})

        config = ClientConfig(max_rics_per_request=50, validate_inputs=False)
        client = LSEGDataClient(config)

        rics = [f"RIC{i}" for i in range(10)]  # 10 RICs, below threshold
        client.get_history(rics, "2024-01-01", "2024-01-31")

        assert mock_rd.get_history.call_count == 1

    @patch("lseg_toolkit.timeseries.client.rd")
    def test_large_list_splits_into_batches(self, mock_rd):
        """Large RIC list should be split into multiple batches."""
        mock_rd.get_history.side_effect = lambda universe, **kwargs: pd.DataFrame(
            {"Instrument": universe, "close": 100.0}
        )

        config = ClientConfig(max_rics_per_request=10, validate_inputs=False)
        client = LSEGDataClient(config)

        rics = [f"RIC{i}" for i in range(25)]  # 25 RICs, 3 batches of 10, 10, 5
        client.get_history(rics, "2024-01-01", "2024-01-31")

        assert mock_rd.get_history.call_count == 3

    @patch("lseg_toolkit.timeseries.client.rd")
    def test_empty_rics_returns_empty(self, mock_rd):
        """Empty RIC list should return empty DataFrame."""
        config = ClientConfig(validate_inputs=False)
        client = LSEGDataClient(config)

        result = client.get_history([], "2024-01-01", "2024-01-31")

        assert result.empty
        assert mock_rd.get_history.call_count == 0


class TestGetHistory:
    """Test get_history method."""

    @patch("lseg_toolkit.timeseries.client.rd")
    def test_get_history_with_date_objects(self, mock_rd):
        """Should accept date objects as well as strings."""
        mock_rd.get_history.return_value = pd.DataFrame({"close": [100.0]})

        config = ClientConfig(validate_inputs=False)
        client = LSEGDataClient(config)

        # Pass date objects
        client.get_history(
            "TYc1",
            start=date(2024, 1, 1),
            end=date(2024, 12, 31),
        )

        # Verify dates were converted to strings
        call_args = mock_rd.get_history.call_args
        assert call_args.kwargs["start"] == "2024-01-01"
        assert call_args.kwargs["end"] == "2024-12-31"

    @patch("lseg_toolkit.timeseries.client.rd")
    def test_get_history_single_ric_string(self, mock_rd):
        """Single RIC string should be converted to list."""
        mock_rd.get_history.return_value = pd.DataFrame({"close": [100.0]})

        config = ClientConfig(validate_inputs=False)
        client = LSEGDataClient(config)

        client.get_history("TYc1", "2024-01-01", "2024-12-31")

        call_args = mock_rd.get_history.call_args
        assert call_args.kwargs["universe"] == ["TYc1"]

    @patch("lseg_toolkit.timeseries.client.rd")
    def test_get_history_none_returns_empty(self, mock_rd):
        """None response should return empty DataFrame."""
        mock_rd.get_history.return_value = None

        config = ClientConfig(validate_inputs=False)
        client = LSEGDataClient(config)

        result = client.get_history("TYc1", "2024-01-01", "2024-12-31")

        assert result.empty


class TestGetData:
    """Test get_data method (snapshot data)."""

    @patch("lseg_toolkit.timeseries.client.rd")
    def test_get_data_basic(self, mock_rd):
        """Should fetch snapshot data."""
        mock_rd.get_data.return_value = pd.DataFrame(
            {
                "Instrument": ["TYc1"],
                "DSPLY_NAME": ["10Y T-Note"],
            }
        )

        config = ClientConfig(validate_inputs=False)
        client = LSEGDataClient(config)

        result = client.get_data("TYc1", ["DSPLY_NAME"])

        assert not result.empty
        mock_rd.get_data.assert_called_once()

    def test_get_data_empty_rics_raises(self):
        """Empty RICs should raise validation error."""
        client = LSEGDataClient()

        with pytest.raises(DataValidationError) as exc_info:
            client.get_data([], ["DSPLY_NAME"])

        assert "cannot be empty" in str(exc_info.value)

    def test_get_data_empty_fields_raises(self):
        """Empty fields should raise validation error."""
        client = LSEGDataClient()

        with pytest.raises(DataValidationError) as exc_info:
            client.get_data("TYc1", [])

        assert "cannot be empty" in str(exc_info.value)


class TestSingleton:
    """Test get_client singleton pattern."""

    def test_get_client_returns_same_instance(self):
        """get_client should return same instance."""
        reset_client()  # Start fresh

        client1 = get_client()
        client2 = get_client()

        assert client1 is client2

    def test_reset_client_clears_singleton(self):
        """reset_client should clear the singleton."""
        reset_client()

        client1 = get_client()
        reset_client()
        client2 = get_client()

        assert client1 is not client2

    def test_get_client_with_custom_config(self):
        """First call with config should use that config."""
        reset_client()

        config = ClientConfig(max_retries=10)
        client = get_client(config)

        assert client.config.max_retries == 10

        reset_client()  # Cleanup


def test_concurrent_requests_initialize_session_once():
    from concurrent.futures import ThreadPoolExecutor

    with (
        patch("lseg_toolkit.timeseries.client.SessionManager") as sessions,
        patch(
            "lseg_toolkit.timeseries.client.rd.get_history",
            return_value=pd.DataFrame({"close": [1]}),
        ),
    ):
        client = LSEGDataClient(ClientConfig(rate_limit_delay=0))
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(
                pool.map(
                    lambda _: client.get_history("TYc1", "2026-01-05", "2026-01-06"),
                    range(20),
                )
            )
        assert sessions.call_count == 1
        client.close()
        client.get_history("TYc1", "2026-01-05", "2026-01-06")
        assert sessions.call_count == 2
        client.close()


def test_concurrent_singleton_access():
    from concurrent.futures import ThreadPoolExecutor

    reset_client()
    with ThreadPoolExecutor(max_workers=8) as pool:
        clients = list(pool.map(lambda _: get_client(), range(32)))
    assert all(client is clients[0] for client in clients)


def test_rate_limit_shared_across_clients(monkeypatch):
    import lseg_toolkit.timeseries.client as module

    clock = [100.0]
    sleeps = []

    def sleep(delay):
        sleeps.append(delay)
        clock[0] += delay

    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "sleep", sleep)
    monkeypatch.setattr(module, "_last_request_time", 0.0)
    LSEGDataClient(ClientConfig(rate_limit_delay=1))._rate_limit()
    LSEGDataClient(ClientConfig(rate_limit_delay=1))._rate_limit()
    assert sleeps == [1.0]


def test_session_owners_do_not_close_each_others_default_session():
    import lseg_toolkit.client.session as module

    with (
        patch.object(module, "rd") as sdk,
        patch.object(module, "load_app_key", return_value=None),
    ):
        first = module.SessionManager()
        second = module.SessionManager()
        try:
            assert sdk.open_session.call_count == 1
            first.close_session()
            sdk.close_session.assert_not_called()
            assert second.is_open
            second.close_session()
            sdk.close_session.assert_called_once()
        finally:
            first.close_session()
            second.close_session()


def test_direct_client_reopens_after_pipeline_cleanup():
    from lseg_toolkit.timeseries.config import TimeSeriesConfig
    from lseg_toolkit.timeseries.enums import AssetClass
    from lseg_toolkit.timeseries.pipeline import TimeSeriesExtractionPipeline

    with (
        patch("lseg_toolkit.timeseries.client.SessionManager") as sessions,
        patch(
            "lseg_toolkit.timeseries.client.rd.get_history",
            return_value=pd.DataFrame({"close": [1]}),
        ),
        patch.object(TimeSeriesExtractionPipeline, "_extract_fx", return_value=[]),
    ):
        client = get_client()
        client.get_history("EUR=", "2026-01-05", "2026-01-06")
        config = TimeSeriesConfig(
            symbols=["EURUSD"], asset_class=AssetClass.FX_SPOT, export_parquet=False
        )
        TimeSeriesExtractionPipeline(config, verbose=False).run()
        client.get_history("EUR=", "2026-01-05", "2026-01-06")
        assert sessions.call_count == 2


@pytest.mark.parametrize("count,explicit", [(4, False), (5, False), (5, True)])
def test_wide_batches_align_on_date_and_preserve_singleton_identity(count, explicit):
    rics = list("ABCDE")[:count]
    dates = pd.date_range("2025-01-02", periods=3)

    def history(universe, **kwargs):
        frames = {}
        for ric in universe:
            i = rics.index(ric)
            start = i // 2 % 2
            frames[ric] = pd.DataFrame(
                {"BID": [i, i + 1]}, index=dates[start : start + 2]
            )
        if len(universe) == 1:
            frame = frames[universe[0]]
            return frame.assign(Instrument=universe[0]) if explicit else frame
        return pd.concat(frames, axis=1, names=["ric", "field"])

    client = LSEGDataClient(ClientConfig(max_rics_per_request=2, rate_limit_delay=0))
    with patch("lseg_toolkit.timeseries.client.rd.get_history", side_effect=history):
        result = client.get_history(rics, "2025-01-02", "2025-01-04")
    assert result.index.equals(dates)
    assert result.columns.names == ["ric", "field"]
    assert result.columns.tolist() == [(ric, "BID") for ric in rics]
    assert result[rics[-1], "BID"].dropna().tolist() == [count - 1, count]


@pytest.mark.parametrize("indexed", [False, True])
def test_stacked_batches_keep_instrument_on_flat_last_batch(indexed):
    day = pd.Timestamp("2025-01-02")
    first = pd.DataFrame({"Instrument": ["A", "B"], "BID": [1, 2]}, index=[day, day])
    if indexed:
        first = first.set_index("Instrument", append=True)
    last = pd.DataFrame({"BID": [3]}, index=[day])
    client = LSEGDataClient(ClientConfig(max_rics_per_request=2, rate_limit_delay=0))
    with patch(
        "lseg_toolkit.timeseries.client.rd.get_history", side_effect=[first, last]
    ):
        result = client.get_history(["A", "B", "C"], "2025-01-02", "2025-01-02")
    assert result.reset_index()["Instrument"].tolist() == ["A", "B", "C"]
    assert result.BID.tolist() == [1, 2, 3]


@pytest.mark.parametrize("operation", ["get_data", "get_history"])
def test_backoff_releases_lock_and_retry_reopens_session(operation):
    from concurrent.futures import ThreadPoolExecutor

    client = LSEGDataClient(ClientConfig(rate_limit_delay=0, max_retries=2))
    reopened = []
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        patch("lseg_toolkit.timeseries.client.SessionManager") as sessions,
        patch(
            f"lseg_toolkit.timeseries.client.rd.{operation}",
            side_effect=[TimeoutError(), pd.DataFrame({"BID": [1]})],
        ),
        patch("lseg_toolkit.timeseries.client.time.sleep") as sleep,
    ):

        def during_backoff(delay):
            pool.submit(client.close).result(timeout=2)
            reopened.append(delay)

        sleep.side_effect = during_backoff
        if operation == "get_data":
            client.get_data("A", ["BID"])
        else:
            client.get_history("A", "2025-01-02", "2025-01-02")
        assert reopened == [1.0]
        assert sessions.call_count == 2


def test_strict_none_propagates_from_later_batch():
    client = LSEGDataClient(
        ClientConfig(max_retries=1, max_rics_per_request=1, rate_limit_delay=0)
    )
    with (
        patch(
            "lseg_toolkit.timeseries.client.rd.get_history",
            side_effect=[pd.DataFrame({"BID": [1]}), None],
        ),
        pytest.raises(DataRetrievalError, match="returned None"),
    ):
        client.get_history(["A", "B"], "2025-01-02", "2025-01-02", raise_on_none=True)


@pytest.mark.parametrize("first_indexed", [False, True])
def test_mixed_stacked_history_batches_preserve_layout_and_instruments(first_indexed):
    from lseg_toolkit.timeseries.fetch import _split_multi_ric_response

    day = pd.Timestamp("2025-01-02")
    first = pd.DataFrame({"Instrument": ["A", "B"], "BID": [1, 2]}, index=[day, day])
    last = pd.DataFrame({"Instrument": ["C"], "BID": [3]}, index=[day])
    if first_indexed:
        first = first.set_index("Instrument", append=True)
    else:
        last = last.set_index("Instrument", append=True)
    client = LSEGDataClient(ClientConfig(max_rics_per_request=2, rate_limit_delay=0))
    with patch(
        "lseg_toolkit.timeseries.client.rd.get_history", side_effect=[first, last]
    ):
        result = client.get_history(["A", "B", "C"], "2025-01-02", "2025-01-02")
    assert result.index.names == first.index.names
    assert result.columns.equals(first.columns)
    split = _split_multi_ric_response(result, {ric: ric for ric in "ABC"})
    assert {ric: frame.BID.tolist() for ric, frame in split.items()} == {
        "A": [1],
        "B": [2],
        "C": [3],
    }


def test_batch_rejects_unexpected_instrument():
    client = LSEGDataClient(ClientConfig(max_rics_per_request=1, rate_limit_delay=0))
    with (
        patch(
            "lseg_toolkit.timeseries.client.rd.get_history",
            return_value=pd.DataFrame({"Instrument": ["X"], "BID": [1]}),
        ),
        pytest.raises(DataRetrievalError, match="Unexpected instrument"),
    ):
        client.get_history(["A", "B"], "2025-01-02", "2025-01-02")


@pytest.mark.parametrize("operation", ["get_history", "get_data"])
@pytest.mark.parametrize(
    "error,attempts", [("session unavailable", 2), ("invalid key", 1)]
)
def test_session_open_failure_preserves_exception_type(operation, error, attempts):
    from lseg_toolkit.exceptions import SessionError

    client = LSEGDataClient(ClientConfig(max_retries=2, retry_delay=0))
    with (
        patch(
            "lseg_toolkit.timeseries.client.SessionManager",
            side_effect=SessionError(error),
        ) as manager,
        pytest.raises(SessionError, match=error),
    ):
        if operation == "get_history":
            client.get_history("ESc1", "2025-01-02", "2025-01-02")
        else:
            client.get_data("ESc1", ["BID"])
    assert manager.call_count == attempts


def test_failed_reconnect_can_recover_through_remaining_owner():
    from lseg_toolkit.client import session
    from lseg_toolkit.exceptions import SessionError

    with (
        patch.object(session, "load_app_key", return_value=None),
        patch.object(session, "rd") as sdk,
        session.SessionManager() as first,
        session.SessionManager() as second,
    ):
        sdk.open_session.side_effect = [RuntimeError("offline"), None]
        with pytest.raises(SessionError, match="offline"):
            first.reconnect()
        assert not first.is_open and not second.is_open
        assert session._session_users == 2
        second.open_session()
        assert first.is_open and second.is_open
        assert session._session_users == 2
    assert session._session_users == 0
    assert sdk.close_session.call_count == 2


def test_validate_date_range_accepts_utc_iso_timestamps():
    client = LSEGDataClient()
    client._validate_date_range("2025-12-01T00:00:00Z", "2025-12-01T23:59:59Z")
    with pytest.raises(DataValidationError, match="cannot be after"):
        client._validate_date_range("2025-12-02T00:00:00Z", "2025-12-01T23:59:59Z")


@pytest.mark.parametrize(
    "exc",
    [
        TypeError("'UniverseContainer' object is not subscriptable"),
        RuntimeError("User does not have permission for this universe"),
    ],
)
def test_retry_fails_fast_on_sdk_typeerror_and_permission_error(exc):
    client = LSEGDataClient(ClientConfig(max_retries=3, retry_delay=1.0))
    calls = 0

    def fail():
        nonlocal calls
        calls += 1
        raise exc

    with (
        patch("lseg_toolkit.timeseries.client.time.sleep") as mock_sleep,
        pytest.raises(DataRetrievalError, match="Permanent failure"),
    ):
        client._retry_with_backoff(fail, "test_op")

    assert calls == 1
    mock_sleep.assert_not_called()


@pytest.mark.parametrize(
    "interval,days,windows",
    [("1min", 30, 1), ("1min", 31, 2), ("hourly", 90, 1), ("hourly", 200, 3)],
)
@patch("lseg_toolkit.timeseries.client.rd")
def test_intraday_history_stays_within_one_provider_page(
    mock_rd, interval, days, windows
):
    """The SDK can stop paging early, so no request may need a second page."""
    first = pd.Timestamp("2026-01-05", tz="UTC")
    last = first + pd.Timedelta(days=days) - pd.Timedelta(seconds=1)

    def history(*, universe, fields, start, end, interval):
        index = pd.date_range(start, end, freq="D")
        return pd.DataFrame({"BID": range(len(index))}, index=index)

    mock_rd.get_history.side_effect = history
    frame = LSEGDataClient(ClientConfig(rate_limit_delay=0)).get_history(
        "EUR=", first.isoformat(), last.isoformat(), interval=interval
    )
    assert mock_rd.get_history.call_count == windows
    assert frame.index.tolist() == pd.date_range(first, periods=days).tolist()
    ends = [
        pd.Timestamp(call.kwargs["end"]) - pd.Timestamp(call.kwargs["start"])
        for call in mock_rd.get_history.call_args_list
    ]
    assert max(ends) < pd.Timedelta(days=30 if interval == "1min" else 90)


@patch("lseg_toolkit.timeseries.client.rd")
def test_daily_history_is_never_split(mock_rd):
    mock_rd.get_history.return_value = pd.DataFrame({"BID": [1]})
    LSEGDataClient(ClientConfig(rate_limit_delay=0)).get_history(
        "EUR=", "1990-01-01", "2026-01-01"
    )
    mock_rd.get_history.assert_called_once()


@patch("lseg_toolkit.timeseries.client.rd")
def test_split_intraday_history_skips_empty_windows_and_keeps_instruments(mock_rd):
    index = pd.to_datetime(["2026-04-10", "2026-04-11"])
    wide = pd.DataFrame({("EUR=", "BID"): [1, 2], ("GBP=", "BID"): [3, 4]}, index=index)
    mock_rd.get_history.side_effect = [pd.DataFrame(), wide]
    frame = LSEGDataClient(ClientConfig(rate_limit_delay=0)).get_history(
        ["EUR=", "GBP="],
        "2026-01-05T00:00:00Z",
        "2026-05-05T23:59:59Z",
        interval="hourly",
    )
    pd.testing.assert_frame_equal(frame, wide)
