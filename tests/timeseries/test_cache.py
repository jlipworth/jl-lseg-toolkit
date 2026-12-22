from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from unittest.mock import MagicMock

import pandas as pd
import pytest

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries.cache import (
    CacheConfig,
    DataCache,
    FetchResult,
    FetchStatus,
    InstrumentNotFoundError,
)
from lseg_toolkit.timeseries.enums import Granularity


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def cache(monkeypatch):
    @contextmanager
    def fake_connection(*args, **kwargs):
        yield object()

    import lseg_toolkit.timeseries.cache as cache_module

    monkeypatch.setattr(cache_module.storage, "get_connection", fake_connection)
    monkeypatch.setattr(cache_module, "get_client", lambda: object())
    monkeypatch.setattr(cache_module, "get_registry", lambda: object())
    coverage = []
    monkeypatch.setattr(
        cache_module, "load_fetch_coverage", lambda *args: list(coverage)
    )
    monkeypatch.setattr(
        cache_module,
        "save_fetch_coverage",
        lambda conn, inst, gran, start, end: coverage.append((start, end)),
    )

    return DataCache(
        CacheConfig(
            validate_instruments=False,
            auto_register_instruments=False,
            max_concurrent_fetches=2,
        )
    )


@pytest.mark.anyio
async def test_async_get_or_fetch_returns_dataframe(cache, monkeypatch):
    expected = pd.DataFrame(
        {"close": [1.0, 2.0]}, index=pd.to_datetime(["2026-01-01", "2026-01-02"])
    )

    async def fake_async_get_or_fetch_single(self, ric, start, end, granularity):
        return FetchResult(
            ric=ric,
            status=FetchStatus.SUCCESS,
            data=expected,
            rows_fetched=len(expected),
        )

    monkeypatch.setattr(
        DataCache, "_async_get_or_fetch_single", fake_async_get_or_fetch_single
    )

    result = await cache.async_get_or_fetch("TYc1", "2026-01-01", "2026-01-02")

    pd.testing.assert_frame_equal(result, expected)


@pytest.mark.anyio
async def test_async_get_or_fetch_raises_not_found(cache, monkeypatch):
    async def fake_async_get_or_fetch_single(self, ric, start, end, granularity):
        return FetchResult(
            ric=ric,
            status=FetchStatus.NOT_FOUND,
            error=f"Unknown instrument: {ric}",
        )

    monkeypatch.setattr(
        DataCache, "_async_get_or_fetch_single", fake_async_get_or_fetch_single
    )

    with pytest.raises(InstrumentNotFoundError, match="Unknown instrument: BADRIC"):
        await cache.async_get_or_fetch("BADRIC", "2026-01-01", "2026-01-02")


@pytest.mark.anyio
async def test_async_get_or_fetch_raises_data_retrieval_error(cache, monkeypatch):
    async def fake_async_get_or_fetch_single(self, ric, start, end, granularity):
        return FetchResult(
            ric=ric,
            status=FetchStatus.FAILED,
            error="LSEG fetch failed",
        )

    monkeypatch.setattr(
        DataCache, "_async_get_or_fetch_single", fake_async_get_or_fetch_single
    )

    with pytest.raises(DataRetrievalError, match="LSEG fetch failed"):
        await cache.async_get_or_fetch("TYc1", "2026-01-01", "2026-01-02")


@pytest.mark.anyio
async def test_async_get_or_fetch_many_returns_results_and_progress(cache, monkeypatch):
    from unittest.mock import Mock

    from lseg_toolkit.timeseries.cache import InstrumentRegistry

    index = pd.to_datetime(["2026-01-02"], utc=True)
    frames = {
        "TYc1": pd.DataFrame({"close": [111.0]}, index=index),
        "USc1": pd.DataFrame({"close": [112.0]}, index=index),
    }
    progress_calls: list[tuple[str, int, int]] = []
    cache.config.validate_instruments = True
    cache.registry = InstrumentRegistry()
    _mock_cache_storage(monkeypatch, pd.DataFrame())
    fetch = Mock(side_effect=lambda ric, *_args: frames[ric])
    monkeypatch.setattr(cache, "_fetch_from_lseg", fetch)

    result = await cache.async_get_or_fetch_many(
        ["TYc1", "BADRIC", "USc1"],
        "2026-01-01",
        "2026-01-02",
        progress_callback=lambda ric, completed, total: progress_calls.append(
            (ric, completed, total)
        ),
    )

    assert [call.args[0] for call in fetch.call_args_list] == ["TYc1", "USc1"]
    pd.testing.assert_frame_equal(result["TYc1"], frames["TYc1"])
    pd.testing.assert_frame_equal(result["USc1"], frames["USc1"])
    assert result["BADRIC"].empty
    assert len(progress_calls) == 3
    assert progress_calls[-1][1:] == (3, 3)
    assert {ric for ric, _, _ in progress_calls} == {"TYc1", "BADRIC", "USc1"}


@pytest.mark.anyio
async def test_async_iter_fetch_yields_results(cache, monkeypatch):
    async def fake_async_get_or_fetch_single(self, ric, start, end, granularity):
        return FetchResult(
            ric=ric,
            status=FetchStatus.SUCCESS,
            data=pd.DataFrame({"close": [1.0]}),
            rows_fetched=1,
        )

    monkeypatch.setattr(
        DataCache, "_async_get_or_fetch_single", fake_async_get_or_fetch_single
    )

    results = [
        result
        async for result in cache.async_iter_fetch(
            ["TYc1", "USc1"],
            "2026-01-01",
            "2026-01-02",
        )
    ]

    assert len(results) == 2
    assert {result.ric for result in results} == {"TYc1", "USc1"}
    assert all(result.success for result in results)


def test_daily_gaps_include_interior_session_but_not_holiday():
    from datetime import date

    from lseg_toolkit.timeseries.cache import DateGap, detect_gaps
    from lseg_toolkit.timeseries.enums import Granularity

    # CME is closed Christmas; Dec 29 is a genuine missing session.
    cached = pd.DataFrame(
        {"close": [1, 2, 3]},
        index=pd.to_datetime(["2025-12-24", "2025-12-26", "2025-12-30"]),
    )
    assert detect_gaps(
        object(),
        "TYc1",
        date(2025, 12, 24),
        date(2025, 12, 30),
        Granularity.DAILY,
        cached_data=cached,
    ) == [DateGap(date(2025, 12, 29), date(2025, 12, 29))]


def test_intraday_expected_bars_detect_missing_hour():
    from datetime import date

    from lseg_toolkit.timeseries.cache import DateGap, detect_gaps
    from lseg_toolkit.timeseries.enums import Granularity

    expected = pd.date_range("2026-01-05 10:00", periods=3, freq="h", tz="UTC")
    cached = pd.DataFrame({"close": [1, 3]}, index=expected[[0, 2]])
    assert detect_gaps(
        object(),
        "EUR=",
        date(2026, 1, 5),
        date(2026, 1, 5),
        Granularity.HOURLY,
        cached_data=cached,
        expected_timestamps=expected,
    ) == [DateGap(date(2026, 1, 5), date(2026, 1, 5))]


def test_unknown_calendar_does_not_claim_interior_coverage():
    from datetime import date

    from lseg_toolkit.timeseries.cache import DateGap, detect_gaps
    from lseg_toolkit.timeseries.enums import Granularity

    cached = pd.DataFrame(
        {"close": [1, 3]}, index=pd.to_datetime(["2026-01-05", "2026-01-07"])
    )
    assert detect_gaps(
        object(),
        "EUR=",
        date(2026, 1, 5),
        date(2026, 1, 7),
        Granularity.DAILY,
        cached_data=cached,
        covered_ranges=[],
    ) == [DateGap(date(2026, 1, 5), date(2026, 1, 7))]


def _mock_cache_storage(monkeypatch, cached):
    import lseg_toolkit.timeseries.cache as module

    monkeypatch.setattr(
        module,
        "get_instrument",
        lambda conn, ric: {"id": 1, "data_shape": "ohlcv", "lseg_ric": ric},
    )
    monkeypatch.setattr(module, "load_timeseries", lambda *args, **kwargs: cached)
    saved = []

    def save(conn, inst, df, gran, **kwargs):
        saved.append(df.copy())
        return len(df)

    monkeypatch.setattr(module, "save_timeseries", save)
    return saved


def test_failed_gap_fetch_preserves_error_even_with_cached_rows(cache, monkeypatch):
    from lseg_toolkit.timeseries.enums import Granularity

    cached = pd.DataFrame({"close": [1]}, index=pd.to_datetime(["2026-01-05"]))
    _mock_cache_storage(monkeypatch, cached)

    def fail(*args):
        raise DataRetrievalError("provider unavailable")

    monkeypatch.setattr(cache, "_fetch_from_lseg", fail)
    result = cache._get_or_fetch_single(
        "EUR=", "2026-01-05", "2026-01-07", Granularity.DAILY
    )
    assert not result.success
    assert not result.complete
    assert "provider unavailable" in result.error
    assert len(result.data) == 1
    with pytest.raises(DataRetrievalError, match="provider unavailable"):
        cache.get_or_fetch("EUR=", "2026-01-05", "2026-01-07")


def test_successful_empty_fetch_is_not_provider_failure(cache, monkeypatch):
    from lseg_toolkit.timeseries.enums import Granularity

    _mock_cache_storage(monkeypatch, pd.DataFrame())
    monkeypatch.setattr(cache, "_fetch_from_lseg", lambda *args: pd.DataFrame())
    result = cache._get_or_fetch_single(
        "EUR=", "2026-01-03", "2026-01-04", Granularity.DAILY
    )
    assert result.success
    assert not result.coverage_verified  # Unknown market calendar, not inferred.
    assert result.data.empty


def test_fetched_and_cached_rows_are_clamped_to_request(cache, monkeypatch):
    cached = pd.DataFrame(
        {"close": [1, 2, 3]},
        index=pd.to_datetime(["2026-01-01", "2026-01-05", "2026-01-20"]),
    )
    saved = _mock_cache_storage(monkeypatch, cached)
    fetched = pd.DataFrame(
        {"close": [4, 5, 6]},
        index=pd.to_datetime(["2026-01-02", "2026-01-06", "2026-01-21"]),
    )
    monkeypatch.setattr(cache, "_fetch_from_lseg", lambda *args: fetched)
    result = cache.get_or_fetch("EUR=", "2026-01-05", "2026-01-07")
    assert result.index.tolist() == list(
        pd.to_datetime(["2026-01-05", "2026-01-06"], utc=True)
    )
    assert saved[0].index.tolist() == [pd.Timestamp("2026-01-06", tz="UTC")]


def test_known_schedule_incomplete_provider_response_raises(cache, monkeypatch):
    _mock_cache_storage(monkeypatch, pd.DataFrame())
    monkeypatch.setattr(cache, "_fetch_from_lseg", lambda *args: pd.DataFrame())
    with pytest.raises(DataRetrievalError, match="coverage remains incomplete"):
        cache.get_or_fetch("TYc1", "2026-01-05", "2026-01-07")


def test_disjoint_persisted_coverage_leaves_interior_gap():
    from datetime import date

    from lseg_toolkit.timeseries.cache import DateGap, detect_gaps
    from lseg_toolkit.timeseries.enums import Granularity

    assert detect_gaps(
        object(),
        "EUR=",
        date(2026, 1, 1),
        date(2026, 1, 10),
        Granularity.DAILY,
        covered_ranges=[
            (date(2025, 12, 20), date(2026, 1, 3)),
            (date(2026, 1, 7), date(2026, 1, 20)),
        ],
    ) == [DateGap(date(2026, 1, 4), date(2026, 1, 6))]


def test_successful_empty_interval_is_cached(cache, monkeypatch):
    from unittest.mock import Mock

    _mock_cache_storage(monkeypatch, pd.DataFrame())
    fetch = Mock(return_value=pd.DataFrame())
    monkeypatch.setattr(cache, "_fetch_from_lseg", fetch)
    assert cache.get_or_fetch("EUR=", "2026-01-03", "2026-01-04").empty
    assert cache.get_or_fetch("EUR=", "2026-01-03", "2026-01-04").empty
    fetch.assert_called_once()


def test_failed_interval_is_not_cached(cache, monkeypatch):
    from unittest.mock import Mock

    _mock_cache_storage(monkeypatch, pd.DataFrame())
    fetch = Mock(side_effect=DataRetrievalError("provider unavailable"))
    monkeypatch.setattr(cache, "_fetch_from_lseg", fetch)
    for _ in range(2):
        with pytest.raises(DataRetrievalError):
            cache.get_or_fetch("EUR=", "2026-01-03", "2026-01-04")
    assert fetch.call_count == 2


def test_adjacent_overlapping_coverage_is_merged():
    from datetime import date

    from lseg_toolkit.timeseries.cache import detect_gaps
    from lseg_toolkit.timeseries.enums import Granularity

    assert (
        detect_gaps(
            object(),
            "EUR=",
            date(2026, 1, 1),
            date(2026, 1, 10),
            Granularity.HOURLY,
            covered_ranges=[
                (date(2026, 1, 1), date(2026, 1, 5)),
                (date(2026, 1, 4), date(2026, 1, 7)),
                (date(2026, 1, 8), date(2026, 1, 10)),
            ],
        )
        == []
    )


def test_today_and_future_coverage_are_refetched():
    from datetime import UTC, datetime, timedelta

    from lseg_toolkit.timeseries.cache import DateGap, detect_gaps
    from lseg_toolkit.timeseries.enums import Granularity

    today = datetime.now(UTC).date()
    tomorrow = today + timedelta(days=1)
    assert detect_gaps(
        object(),
        "EUR=",
        today,
        tomorrow,
        Granularity.HOURLY,
        covered_ranges=[(today, tomorrow)],
    ) == [DateGap(today, tomorrow)]


def test_public_detect_gaps_loads_persisted_coverage(monkeypatch):
    from datetime import date

    import lseg_toolkit.timeseries.cache as module
    from lseg_toolkit.timeseries.enums import Granularity

    monkeypatch.setattr(module, "get_instrument_id", lambda *args: 7)
    monkeypatch.setattr(
        module,
        "load_fetch_coverage",
        lambda *args: [(date(2026, 1, 1), date(2026, 1, 10))],
    )
    assert (
        module.detect_gaps(
            object(), "EUR=", date(2026, 1, 3), date(2026, 1, 4), Granularity.HOURLY
        )
        == []
    )


def test_known_schedule_refreshes_today_without_requiring_future_bars():
    from datetime import UTC, datetime, timedelta

    from lseg_toolkit.timeseries.cache import DateGap, detect_gaps
    from lseg_toolkit.timeseries.enums import Granularity

    today = datetime.now(UTC).date()
    tomorrow = today + timedelta(days=1)
    expected = pd.date_range(today, tomorrow, tz="UTC")
    cached = pd.DataFrame({"close": [1]}, index=expected[:1])
    assert detect_gaps(
        object(),
        "TYc1",
        today,
        tomorrow,
        Granularity.DAILY,
        cached_data=cached,
        expected_timestamps=expected,
    ) == [DateGap(today, tomorrow)]
    assert (
        detect_gaps(
            object(),
            "TYc1",
            today,
            tomorrow,
            Granularity.DAILY,
            cached_data=cached,
            expected_timestamps=expected,
            refresh_mutable=False,
        )
        == []
    )


def test_postfetch_unknown_schedule_ignores_mutable_dates():
    from datetime import UTC, datetime, timedelta

    from lseg_toolkit.timeseries.cache import detect_gaps
    from lseg_toolkit.timeseries.enums import Granularity

    today = datetime.now(UTC).date()
    yesterday = today - timedelta(days=1)
    assert (
        detect_gaps(
            object(),
            "EUR=",
            yesterday,
            today + timedelta(days=1),
            Granularity.HOURLY,
            covered_ranges=[(yesterday, yesterday)],
            refresh_mutable=False,
        )
        == []
    )
    assert (
        detect_gaps(
            object(),
            "EUR=",
            today,
            today,
            Granularity.HOURLY,
            covered_ranges=[],
            refresh_mutable=False,
        )
        == []
    )


def test_exception_identity():
    from lseg_toolkit import exceptions, timeseries

    assert (
        timeseries.InstrumentNotFoundError
        is InstrumentNotFoundError
        is exceptions.InstrumentNotFoundError
    )


def test_refresh_canonicalizes_mixed_timezones_and_prefers_new_rows(cache, monkeypatch):
    from lseg_toolkit.timeseries.enums import Granularity

    hours = pd.date_range("2025-01-02", periods=24, freq="h", tz="UTC")
    cached = pd.DataFrame({"close": -1.0}, index=hours[:-1].tz_convert("US/Eastern"))
    saved = _mock_cache_storage(monkeypatch, cached)
    cache.config.expected_timestamps = lambda *args: hours
    provider = pd.DataFrame(
        {"TRDPRC_1": range(24), "ACVOL_UNS": 5}, index=hours.tz_localize(None)
    )
    monkeypatch.setattr(cache, "_fetch_from_lseg", lambda *args: provider)
    result = cache._get_or_fetch_single(
        "ZN", "2025-01-02", "2025-01-02", Granularity.HOURLY
    )
    assert result.success and result.coverage_verified
    assert (
        result.rows_from_cache == 23 and result.rows_fetched == result.total_rows == 24
    )
    assert result.data.index.equals(hours)
    assert result.data.columns.tolist() == ["close", "volume"]
    assert result.data.close.tolist() == list(range(24))
    assert saved[0].index.equals(hours)
    assert provider.index.tz is None


def test_volume_only_bar_cannot_satisfy_schedule(cache, monkeypatch):
    from lseg_toolkit.timeseries.enums import Granularity

    saved = _mock_cache_storage(monkeypatch, pd.DataFrame())
    hours = pd.date_range("2025-01-02", periods=2, freq="h")
    cache.config.expected_timestamps = lambda *args: hours
    provider = pd.DataFrame({"TRDPRC_1": [3, pd.NA], "ACVOL_UNS": [5, 6]}, index=hours)
    monkeypatch.setattr(cache, "_fetch_from_lseg", lambda *args: provider)
    result = cache._get_or_fetch_single(
        "ZN", "2025-01-02", "2025-01-02", Granularity.HOURLY
    )
    assert not result.success and not result.coverage_verified
    assert result.total_rows == len(saved[0]) == 1


@pytest.mark.parametrize(
    "alias,ric,asset",
    [
        ("ZN", "TYc1", "bond_futures"),
        ("CLc1", "CLc1", "commodity_futures"),
        ("GCc1", "GCc1", "commodity_futures"),
        ("LCOc1", "LCOc1", "commodity_futures"),
        ("VXc1", "VXc1", "index_futures"),
        ("6E", "UROc1", "fx_futures"),
        ("SR3", "SRAc1", "stir_futures"),
        ("CUSTOM.O", "CUSTOM.O", "equity"),
    ],
)
def test_auto_registration_and_fetch_use_canonical_ric(
    cache, monkeypatch, alias, ric, asset
):
    from unittest.mock import MagicMock

    import lseg_toolkit.timeseries.cache as module

    cache.registry = module.InstrumentRegistry()
    cache.config.auto_register_instruments = True
    cache.config.validate_instruments = alias != "CUSTOM.O"
    monkeypatch.setattr(module, "get_instrument", lambda *args: None)
    monkeypatch.setattr(
        module, "load_timeseries", lambda *args, **kwargs: pd.DataFrame()
    )
    save = MagicMock(return_value=7)
    monkeypatch.setattr(module, "save_instrument", save)
    monkeypatch.setattr(module, "save_timeseries", MagicMock())
    fetch = MagicMock(
        return_value=pd.DataFrame(
            {"TRDPRC_1": [1]}, index=pd.to_datetime(["2025-01-02"])
        )
    )
    monkeypatch.setattr(cache, "_fetch_from_lseg", fetch)
    assert len(cache.get_or_fetch(alias, "2025-01-02", "2025-01-02")) == 1
    assert fetch.call_args.args[0] == ric
    assert save.call_args.kwargs["lseg_ric"] == ric
    assert save.call_args.kwargs["asset_class"].value == asset
    assert save.call_args.kwargs["data_shape"].value == "ohlcv"


def test_eurex_historical_schedule_resolved_once(cache, monkeypatch):
    from unittest.mock import Mock

    from lseg_toolkit.timeseries import calendars as module

    assert module.resolve_exchange_alias("EUREX") == "XEUR"
    _mock_cache_storage(monkeypatch, pd.DataFrame())
    cache.config.exchange_calendars["FGBL"] = "EUREX"
    schedule = Mock(wraps=module.sessions_in_range)
    monkeypatch.setattr(module, "sessions_in_range", schedule)
    frame = pd.DataFrame({"TRDPRC_1": [2]}, index=pd.to_datetime(["1999-01-04"]))
    monkeypatch.setattr(cache, "_fetch_from_lseg", lambda *args: frame)
    assert len(cache.get_or_fetch("FGBL", "1999-01-04", "1999-01-04")) == 1
    schedule.assert_called_once()


def test_public_gap_check_reads_only_keys(monkeypatch):
    from datetime import date
    from unittest.mock import Mock

    import lseg_toolkit.timeseries.cache as module
    from lseg_toolkit.timeseries.enums import Granularity

    keys = pd.date_range("2025-01-02", periods=2, freq="h", tz="UTC")
    load = Mock(return_value=keys[:1])
    monkeypatch.setattr(module, "load_timestamps", load)
    day = date(2025, 1, 2)
    conn = object()
    assert module.detect_gaps(
        conn, "TYc1", day, day, Granularity.HOURLY, expected_timestamps=keys
    ) == [module.DateGap(day, day)]
    load.assert_called_once_with(conn, "TYc1", day, day, Granularity.HOURLY)


def test_sdk_none_is_not_cached_as_successful_empty_history(cache, monkeypatch):
    from unittest.mock import Mock

    from lseg_toolkit.timeseries import client

    _mock_cache_storage(monkeypatch, pd.DataFrame())
    monkeypatch.setattr(client, "SessionManager", Mock())
    history = Mock(return_value=None)
    monkeypatch.setattr(client.rd, "get_history", history)
    cache.client = client.LSEGDataClient(
        client.ClientConfig(max_retries=1, rate_limit_delay=0)
    )
    for _ in range(2):
        with pytest.raises(DataRetrievalError, match="returned None"):
            cache.get_or_fetch("EUR=", "2026-01-03", "2026-01-04")
    assert history.call_count == 2


@pytest.mark.parametrize(
    "symbol, rank",
    [("FF", 1), ("FF_CONTINUOUS", 1), ("FFc13", 13), ("FF_CONTINUOUS_99", 99)],
)
@pytest.mark.parametrize("interval", ["daily", "hourly"])
def test_ff_refresh_preserves_labeled_history(
    cache, monkeypatch, symbol, rank, interval
):
    from datetime import date
    from unittest.mock import Mock

    from lseg_toolkit.timeseries.cache import InstrumentRegistry
    from lseg_toolkit.timeseries.enums import AssetClass, Granularity
    from lseg_toolkit.timeseries.stir_futures.contracts import (
        get_continuous_rank_contract,
    )

    registry = InstrumentRegistry()
    registry.validate(symbol)
    ric = f"FFc{rank}"
    assert registry.provider_ric(symbol) == ric
    assert registry.get_asset_class(symbol) == AssetClass.STIR_FUTURES
    hourly = interval == "hourly"
    index = pd.date_range(
        "2025-09-30 22:00" if hourly else "2025-09-30",
        periods=2 if hourly else 1,
        freq="h",
    )
    day = date(2025, 10, 1) if hourly else date(2025, 9, 30)
    values = (
        {"BID": [94.0, None], "ASK": [96.0, 96.0], "TRDPRC_1": [93.0, 94.0]}
        if hourly
        else {"SETTLE": [95.0]}
    )
    saved = _mock_cache_storage(
        monkeypatch,
        pd.DataFrame(
            {"close": [90.0], "session_date": [day], "source_contract": ["old"]},
            index=index[:1],
        ),
    )
    cache.client = Mock()
    cache.client.get_history.return_value = pd.concat(
        {ric: pd.DataFrame(values, index=index)}, axis=1
    )
    cache.get_or_fetch(symbol, "2025-09-30", "2025-09-30", Granularity(interval))
    kwargs = cache.client.get_history.call_args.kwargs
    assert kwargs["raise_on_none"] and kwargs["rics"] == ric
    assert kwargs["interval"] == interval
    (frame,) = saved
    assert frame.close.tolist() == ([95.0, 94.0] if hourly else [95.0])
    assert frame.implied_rate.tolist() == ([5.0, 6.0] if hourly else [5.0])
    assert frame.session_date.tolist() == [day] * len(index)
    assert frame.source_contract.tolist() == [
        get_continuous_rank_contract("FF", day, rank=rank)
    ] * len(index)


def test_cache_wide_singleton_and_invalid_response_coverage(cache, monkeypatch):
    from unittest.mock import Mock

    saved = _mock_cache_storage(monkeypatch, pd.DataFrame())
    index = pd.to_datetime(["2025-01-02"])
    cache.client = Mock()
    cache.client.get_history.side_effect = [
        pd.DataFrame({("ESc1", "UNKNOWN"): [1.0]}, index=index),
        pd.DataFrame({("ESc1", "TRDPRC_1"): [5040.0]}, index=index),
    ]
    with pytest.raises(DataRetrievalError, match="No writable"):
        cache.get_or_fetch("ESc1", "2025-01-02", "2025-01-02")
    assert not saved
    result = cache.get_or_fetch("ESc1", "2025-01-02", "2025-01-02")
    assert result.close.tolist() == saved[0].close.tolist() == [5040.0]


def test_registry_matches_hang_seng_universes():
    from lseg_toolkit.timeseries.cache import InstrumentRegistry
    from lseg_toolkit.timeseries.enums import AssetClass
    from lseg_toolkit.timeseries.scheduler.universes import build_universe

    registry = InstrumentRegistry()
    for group, symbol, ric, asset in [
        ("equity_indices", "HSI", ".HSI", AssetClass.EQUITY_INDEX),
        ("index_futures", "HSI_FUT", "HSIc1", AssetClass.INDEX_FUTURES),
    ]:
        spec = next(s for s in build_universe(group) if s.symbol == symbol)
        registry.validate(symbol)
        assert registry.provider_ric(symbol) == spec.ric == ric
        assert registry.get_asset_class(symbol) == spec.asset_class == asset


def test_eur_ois_and_full_ff_rank_registry():
    from lseg_toolkit.timeseries.cache import InstrumentRegistry
    from lseg_toolkit.timeseries.constants import EUR_OIS_TENORS, get_eur_ois_ric
    from lseg_toolkit.timeseries.enums import AssetClass

    registry = InstrumentRegistry()
    for tenor in EUR_OIS_TENORS:
        ric = get_eur_ois_ric(tenor)
        registry.validate(ric)
        assert registry.provider_ric(ric.rstrip("=")) == ric
        assert registry.get_asset_class(ric) == AssetClass.OIS
    for rank in range(1, 100):
        ric = f"FFc{rank}"
        registry.validate(ric)
        assert registry.get_asset_class(ric) == AssetClass.STIR_FUTURES
    assert not any(registry.is_valid(ric) for ric in ("FFc0", "FFc01", "FFc100"))


def test_invalid_ff_response_and_zero_writes_leave_gap_retryable(cache, monkeypatch):
    from unittest.mock import Mock

    from lseg_toolkit.timeseries import cache as module

    _mock_cache_storage(monkeypatch, pd.DataFrame())
    save = Mock(side_effect=[0, 1])
    monkeypatch.setattr(module, "save_timeseries", save)
    cache.client = Mock()
    index = pd.to_datetime(["2025-01-02"])
    valid = pd.DataFrame({"SETTLE": [95.0]}, index=index)
    cache.client.get_history.side_effect = [
        None,
        pd.DataFrame({"UNKNOWN": [1]}, index=index),
        valid,
        valid,
    ]
    for error in (
        "No provider response",
        "No usable Fed Funds prices",
        "No observations saved",
    ):
        with pytest.raises(DataRetrievalError, match=error):
            cache.get_or_fetch("FFc1", "2025-01-02", "2025-01-02")
    result = cache.get_or_fetch("FFc1", "2025-01-02", "2025-01-02")
    assert result.close.tolist() == [95.0]
    assert save.call_count == 2


def test_database_released_for_all_provider_calls(cache, monkeypatch):
    from datetime import date
    from unittest.mock import Mock

    from lseg_toolkit.timeseries import cache as module
    from lseg_toolkit.timeseries.enums import DataShape

    read, write = object(), object()
    connections = iter([read, write])
    events = []

    @contextmanager
    def connect():
        conn = next(connections)
        events.append(("enter", conn))
        yield conn
        events.append(("exit", conn))

    def history(*, rics, start, end, interval, raise_on_none):
        assert events[-1][0] in {"exit", "history"}
        assert raise_on_none and rics == "ESc1"
        assert pd.Timestamp(start) == pd.Timestamp(end) - pd.Timedelta(days=1)
        events.append(("history", end))
        return pd.DataFrame({"TRDPRC_1": [5]}, index=pd.to_datetime([end]))

    def save(conn, instrument_id, frame, interval, *, data_shape):
        assert conn is write and instrument_id == 1 and data_shape == DataShape.OHLCV
        events.append(("save", frame.index[0].date()))
        return len(frame)

    def coverage(conn, instrument_id, interval, start, end):
        assert conn is write and instrument_id == 1
        events.append(("coverage", start))

    _mock_cache_storage(monkeypatch, pd.DataFrame())
    monkeypatch.setattr(module.storage, "get_connection", connect)
    middle = date(2025, 1, 2)
    monkeypatch.setattr(module, "load_fetch_coverage", lambda *args: [(middle, middle)])
    monkeypatch.setattr(module, "save_timeseries", save)
    monkeypatch.setattr(module, "save_fetch_coverage", coverage)
    cache.client = Mock()
    cache.client.get_history.side_effect = history
    first, last = date(2025, 1, 1), date(2025, 1, 3)
    assert len(cache.get_or_fetch("ESc1", first, last)) == 2
    assert events == [
        ("enter", read),
        ("exit", read),
        ("history", first.isoformat()),
        ("history", last.isoformat()),
        ("enter", write),
        ("save", first),
        ("coverage", first),
        ("save", last),
        ("coverage", last),
        ("exit", write),
    ]


def test_reassigned_instrument_does_not_receive_stale_rows(cache, monkeypatch):
    from unittest.mock import Mock

    from lseg_toolkit.timeseries import cache as module

    saved = _mock_cache_storage(monkeypatch, pd.DataFrame())
    initial = {"id": 1, "data_shape": "ohlcv", "lseg_ric": "ESc1"}
    lookup = Mock(side_effect=[initial, dict(initial, lseg_ric="TYc1")])
    monkeypatch.setattr(module, "get_instrument", lookup)
    cache.client = Mock()
    cache.client.get_history.return_value = pd.DataFrame(
        {"TRDPRC_1": [1]}, index=pd.to_datetime(["2025-01-02"])
    )
    with pytest.raises(DataRetrievalError, match="Instrument changed"):
        cache.get_or_fetch("ESc1", "2025-01-02", "2025-01-02")
    assert not saved


def test_later_write_failure_rolls_back_observations_and_coverage(cache, monkeypatch):
    from datetime import date
    from unittest.mock import MagicMock, Mock

    from lseg_toolkit.timeseries import cache as module
    from lseg_toolkit.timeseries.storage import connection

    _mock_cache_storage(monkeypatch, pd.DataFrame())
    pool = MagicMock()
    read, write = Mock(), Mock()
    pool.connection.return_value.__enter__.side_effect = [read, write]
    monkeypatch.setattr(connection, "get_pool", lambda config: pool)
    monkeypatch.setattr(module.storage, "get_connection", connection.get_connection)
    middle = date(2025, 1, 2)
    monkeypatch.setattr(module, "load_fetch_coverage", lambda *args: [(middle, middle)])
    save = Mock(side_effect=[1, 0])
    coverage = Mock()
    monkeypatch.setattr(module, "save_timeseries", save)
    monkeypatch.setattr(module, "save_fetch_coverage", coverage)
    cache.client = Mock()
    cache.client.get_history.side_effect = [
        pd.DataFrame({"TRDPRC_1": [1]}, index=pd.to_datetime([day]))
        for day in ["2025-01-01", "2025-01-03"]
    ]
    with pytest.raises(DataRetrievalError, match="No observations saved"):
        cache.get_or_fetch("ESc1", "2025-01-01", "2025-01-03")
    read.commit.assert_called_once()
    assert save.call_count == 2
    assert all(call.args[0] is write for call in save.call_args_list)
    coverage.assert_called_once()
    assert coverage.call_args.args[0] is write
    write.rollback.assert_called_once()
    write.commit.assert_not_called()


def test_concurrent_registration_loads_existing_observations(cache, monkeypatch):
    from datetime import date
    from unittest.mock import Mock

    from lseg_toolkit.timeseries import cache as module

    populated = pd.DataFrame(
        {"close": [101.5]}, index=pd.to_datetime(["2025-01-02"], utc=True)
    )
    cache.registry = module.InstrumentRegistry()
    monkeypatch.setattr(module, "get_instrument", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "save_instrument", lambda *args, **kwargs: 7)
    monkeypatch.setattr(
        module,
        "load_fetch_coverage",
        lambda *args: [(date(2025, 1, 2), date(2025, 1, 2))],
    )
    monkeypatch.setattr(module, "load_timeseries", lambda *args, **kwargs: populated)
    cache.config.auto_register_instruments = True
    cache.client = Mock()

    df = cache.get_or_fetch("ESc1", "2025-01-02", "2025-01-02")

    assert len(df) == 1
    assert df["close"].iloc[0] == 101.5
    cache.client.get_history.assert_not_called()


def test_write_phase_locks_instrument_row_for_share(cache, monkeypatch):
    from unittest.mock import MagicMock, Mock

    from lseg_toolkit.timeseries import cache as module

    _mock_cache_storage(monkeypatch, pd.DataFrame())
    calls: list[bool] = []

    def locked_lookup(conn, symbol, *, for_share: bool = False):
        calls.append(for_share)
        return {"id": 1, "data_shape": "ohlcv", "lseg_ric": "ESc1"}

    monkeypatch.setattr(module, "get_instrument", locked_lookup)
    monkeypatch.setattr(module, "save_timeseries", MagicMock(return_value=1))
    cache.client = Mock()
    cache.client.get_history.return_value = pd.DataFrame(
        {"TRDPRC_1": [99.0]}, index=pd.to_datetime(["2025-01-02"])
    )

    cache.get_or_fetch("ESc1", "2025-01-02", "2025-01-02")

    assert calls == [False, True]


@pytest.mark.anyio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_many_fx_gaps_share_one_request_and_lock_each_write(
    cache, monkeypatch, asynchronous
):
    from unittest.mock import Mock

    from lseg_toolkit.timeseries import cache as module

    rics = ["EUR=", "GBP=", "JPY="]
    events = []

    def lookup(_conn, symbol, *, for_share=False):
        events.append((symbol, for_share))
        return {"id": rics.index(symbol) + 1, "lseg_ric": symbol, "data_shape": "quote"}

    saved = _mock_cache_storage(monkeypatch, pd.DataFrame())
    monkeypatch.setattr(module, "get_instrument", lookup)
    cache.client = Mock()
    cache.client.get_history.return_value = pd.DataFrame(
        {(ric, "BID"): [0.0, i + 1.0, 0.0] for i, ric in enumerate(rics)},
        index=pd.date_range("2025-11-30", periods=3),
    )
    args = (rics, "2025-12-01", "2025-12-01")
    results = (
        await cache.async_get_or_fetch_many(*args)
        if asynchronous
        else cache.get_or_fetch_many(*args)
    )
    cache.client.get_history.assert_called_once_with(
        rics=rics,
        start="2025-11-30",
        end="2025-12-01",
        fields=None,
        interval="daily",
        raise_on_none=True,
    )
    assert events == [(ric, lock) for lock in (False, True) for ric in rics]
    assert list(results) == rics
    for i, ric in enumerate(rics):
        assert results[ric].bid.tolist() == [i + 1.0]
        assert saved[i].index.tolist() == [pd.Timestamp("2025-12-01", tz="UTC")]


def test_missing_null_and_out_of_window_rics_retry_individually():
    from datetime import date
    from unittest.mock import Mock

    from lseg_toolkit.timeseries.cache import fetch_batch_history
    from lseg_toolkit.timeseries.enums import Granularity

    day = date(2025, 12, 1)
    client = Mock()
    client.config.max_rics_per_request = 4
    client.get_history.side_effect = [
        pd.DataFrame(
            {"Instrument": ["A", "B", "C"], "BID": [1.0, None, 3.0]},
            index=[day, day, date(2025, 11, 30)],
        ),
        pd.DataFrame({"BID": [2.0]}, index=[day]),
        TypeError("bad C"),
        None,
        pd.DataFrame({"BID": [5.0]}, index=[day]),
    ]
    results = fetch_batch_history(client, list("ABCDE"), day, day, Granularity.DAILY)
    assert [call.kwargs["rics"] for call in client.get_history.call_args_list] == [
        list("ABCD"),
        "B",
        "C",
        "D",
        "E",
    ]
    assert [results[ric].BID.item() for ric in "ABE"] == [1, 2, 5]
    assert isinstance(results["C"], TypeError)
    assert isinstance(results["D"], DataRetrievalError)


def test_mixed_batch_separates_ff_ranks_and_clamps_hourly_history():
    from datetime import date
    from unittest.mock import Mock

    from lseg_toolkit.timeseries.cache import fetch_batch_history
    from lseg_toolkit.timeseries.enums import Granularity

    day = date(2025, 12, 1)
    index = pd.date_range("2025-11-30 23:00", periods=26, freq="h")
    client = Mock()
    client.get_history.side_effect = [
        pd.DataFrame({(ric, "BID"): 1.0 for ric in ["EUR=", "GBP="]}, index=index),
        pd.DataFrame(
            {(ric, "TRDPRC_1"): 95.0 for ric in ["FFc1", "FFc2"]}, index=index
        ),
    ]
    rics = ["FF_CONTINUOUS", "EUR=", "FFc2", "GBP="]
    results = fetch_batch_history(client, rics, day, day, Granularity.HOURLY)
    assert list(results) == rics
    assert all(
        frame.index.equals(index[1:-1].tz_localize("UTC")) for frame in results.values()
    )
    assert results["FFc2"].source_contract.notna().all()
    regular, funds = client.get_history.call_args_list
    assert regular.kwargs["rics"] == ["EUR=", "GBP="]
    assert funds.kwargs["rics"] == ["FFc1", "FFc2"]
    for call in (regular, funds):
        assert call.kwargs["raise_on_none"]
        assert call.kwargs["start"] == "2025-12-01T00:00:00Z"
        assert call.kwargs["end"] == "2025-12-01T23:59:59Z"


@pytest.mark.parametrize("interval", list(Granularity))
def test_single_history_requests_entire_utc_day_and_excludes_neighbors(
    monkeypatch, interval
):
    from lseg_toolkit.timeseries.cache import fetch_single_history
    from lseg_toolkit.timeseries.client import LSEGDataClient

    day = date(2025, 12, 1)
    client = LSEGDataClient()
    monkeypatch.setattr(client, "_ensure_session", lambda: None)
    monkeypatch.setattr(client, "_rate_limit", lambda: None)
    calendar = interval in (Granularity.DAILY, Granularity.WEEKLY, Granularity.MONTHLY)
    index = (
        pd.date_range("2025-11-30", periods=3)
        if calendar
        else pd.date_range("2025-11-30 23:00", periods=26, freq="h")
    )
    sdk = MagicMock(return_value=pd.DataFrame({"BID": 1.0}, index=index))
    uses_sdk = calendar or interval == Granularity.TICK
    name = "rd.get_history" if uses_sdk else "request_bars"
    monkeypatch.setattr(f"lseg_toolkit.timeseries.client.{name}", sdk)
    result = fetch_single_history(client, "EUR=", day, day, interval)
    if uses_sdk:
        sdk.assert_called_once_with(
            universe=["EUR="],
            fields=None,
            interval=interval.value,
            start="2025-11-30" if calendar else "2025-12-01T00:00:00Z",
            end="2025-12-01" if calendar else "2025-12-01T23:59:59Z",
        )
    else:
        sdk.assert_called_once_with(
            "EUR=", "2025-12-01T00:00:00Z", "2025-12-01T23:59:59Z", interval.value, None
        )
    assert result.index.equals(index[1:-1].tz_localize("UTC"))
