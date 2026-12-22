"""Offline regression tests for extraction correctness; no service calls."""

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries.config import TimeSeriesConfig
from lseg_toolkit.timeseries.enums import RollMethod
from lseg_toolkit.timeseries.fetch import (
    _split_multi_ric_response,
    get_bond_contract_chain,
)
from lseg_toolkit.timeseries.pipeline import (
    ExtractionResult,
    TimeSeriesExtractionPipeline,
)
from lseg_toolkit.timeseries.rolling import (
    _detect_roll_dates_fixed,
    _ordered_contracts,
)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """Fail at once, rather than wait or connect, when a test forgets a double."""
    for name in ("get_connection", "get_client"):
        monkeypatch.setattr(
            f"lseg_toolkit.timeseries.pipeline.{name}",
            MagicMock(side_effect=AssertionError(f"unexpected {name}")),
        )


def answering(frames):
    """Answer each requested RIC from ``frames``, and with no rows otherwise."""

    def grouped(_client, requests, *_args, **_kwargs):
        for target, ric, start, end in requests:
            yield target, start, end, frames.get(ric, pd.DataFrame())

    return patch.multiple(
        "lseg_toolkit.timeseries.pipeline",
        fetch_grouped_history=MagicMock(side_effect=grouped),
        get_client=MagicMock(),
    )


def pipeline(**kwargs):
    """Skip coverage planning, which needs a database, unless a test asks for it."""
    kwargs.setdefault("refresh", True)
    return TimeSeriesExtractionPipeline(
        TimeSeriesConfig(
            symbols=kwargs.pop("symbols", ["ZN"]),
            start_date=date(2025, 12, 1),
            end_date=date(2026, 1, 31),
            export_parquet=False,
            **kwargs,
        ),
        verbose=False,
    )


def frame(price=100):
    return pd.DataFrame(
        {"close": [price], "volume": [10]}, index=pd.to_datetime(["2026-01-02"])
    )


def success(symbol="ZN"):
    return ExtractionResult(symbol, 1, date(2026, 1, 2), date(2026, 1, 2), True)


def test_chain_crosses_year_and_includes_following_quarter():
    assert get_bond_contract_chain(
        "ZN", date(2025, 12, 1), date(2026, 1, 31), as_of=date(2026, 9, 10)
    ) == [
        "TYZ25^2",
        "TYH26^2",
        "TYM26^2",
    ]
    assert get_bond_contract_chain(
        "TYc1", date(2026, 1, 1), date(2026, 2, 1), as_of=date(2026, 9, 10)
    ) == [
        "TYH26^2",
        "TYM26^2",
    ]


def test_continuous_roots_fetched_and_built_separately():
    p = pipeline(symbols=["ZN", "ZB"], continuous=True)

    def fetch(contracts, *args, **kwargs):
        assert kwargs["continuous"] is False
        return {ric: frame() for ric in contracts}

    with (
        patch(
            "lseg_toolkit.timeseries.pipeline.fetch_futures", side_effect=fetch
        ) as fetch_mock,
        patch.object(
            p,
            "_build_and_store_continuous",
            side_effect=lambda symbol, data: success(symbol),
        ) as build,
    ):
        assert len(p._extract_futures()) == 2
    assert fetch_mock.call_args_list[0].args[0] == ["TYZ25^2", "TYH26^2", "TYM26^2"]
    assert fetch_mock.call_args_list[1].args[0] == ["USZ25^2", "USH26^2", "USM26^2"]
    for call in build.call_args_list:
        prefix = "TY" if call.args[0] == "ZN" else "US"
        assert all(ric.startswith(prefix) for ric in call.args[1])


@pytest.mark.parametrize(
    "method,symbols",
    [
        ("_extract_futures", ["ZN", "ZB"]),
        ("_extract_fx", ["EURUSD"]),
        ("_extract_ois", ["1M"]),
        ("_extract_fras", ["1X4"]),
        ("_extract_treasury_yields", ["10Y"]),
    ],
)
def test_missing_responses_are_failures(method, symbols):
    p = pipeline(symbols=symbols)
    with answering({}):
        results = getattr(p, method)()
    assert len(results) == len(symbols)
    assert all(not result.success for result in results)


def test_failure_does_not_silently_drop_partial_batch():
    p = pipeline(symbols=["ZN", "ZB"])
    with (
        answering({"TYc1": frame()}),
        patch.object(
            p,
            "_store_timeseries",
            side_effect=lambda **kw: (
                success(kw["symbol"])
                if not kw["df"].empty
                else ExtractionResult(kw["symbol"], 0, None, None, False)
            ),
        ),
    ):
        results = p._extract_futures()
    assert [r.success for r in results] == [True, False]


def test_roll_order_is_chronological_not_month_code_order():
    data = {
        ric: pd.DataFrame({"close": [100]}, index=pd.to_datetime([end]))
        for ric, end in [
            ("TYZ25", "2025-12-19"),
            ("TYH26", "2026-03-20"),
            ("TYM26", "2026-06-19"),
        ]
    }
    events = _detect_roll_dates_fixed(data, days_before=0)
    assert [(e[1], e[2]) for e in events] == [("TYZ25", "TYH26"), ("TYH26", "TYM26")]
    assert _ordered_contracts({"TYH6": frame(), "TYZ5^2": frame()}) == [
        "TYZ5^2",
        "TYH6",
    ]


def test_roll_days_forwarded_and_failed_save_does_not_write_events():
    p = pipeline(
        continuous=True, roll_method=RollMethod.FIXED_DAYS, roll_days_before=12
    )
    with (
        patch(
            "lseg_toolkit.timeseries.pipeline.build_continuous",
            return_value=(frame(), []),
        ) as build,
        patch.object(
            p,
            "_store_timeseries",
            return_value=ExtractionResult("ZN", 0, None, None, False),
        ),
        patch("lseg_toolkit.timeseries.pipeline.get_connection") as conn,
    ):
        result = p._build_and_store_continuous("ZN", {"TYH26": frame()})
    assert build.call_args.kwargs["roll_days_before"] == 12
    assert not result.success
    conn.assert_not_called()


def test_run_exports_successful_symbols_and_closes_client():
    p = pipeline()
    p.config.export_parquet = True
    client = MagicMock()
    path = Path("/tmp/not-written.parquet")
    with (
        patch.object(p, "_extract_futures", return_value=[success()]),
        patch(
            "lseg_toolkit.timeseries.pipeline.export_to_parquet", return_value=[path]
        ) as export,
        patch("lseg_toolkit.timeseries.pipeline.get_client", return_value=client),
    ):
        result = p.run()
    assert result.parquet_files == [path]
    assert result.results[0].parquet_path == path
    assert export.call_args.kwargs["symbol"] == "ZN"
    client.close.assert_called_once()


def test_export_failure_is_reported():
    p = pipeline()
    p.config.export_parquet = True
    with (
        patch.object(p, "_extract_futures", return_value=[success()]),
        patch(
            "lseg_toolkit.timeseries.pipeline.export_to_parquet",
            side_effect=OSError("disk full"),
        ),
        patch("lseg_toolkit.timeseries.pipeline.get_client"),
    ):
        result = p.run()
    assert result.failure_count == 1
    assert "Data stored, but Parquet export failed" in result.results[0].error


def test_unidentified_multi_response_not_assigned_to_wrong_symbol():
    with pytest.raises(DataRetrievalError):
        _split_multi_ric_response(frame(), {"ZN": "TYc1", "ZB": "USc1"})


def test_aliases_and_single_instrument_column_are_split():
    data = frame().assign(Instrument="TYc1")
    result = _split_multi_ric_response(data, {"ZN": "TYc1", "TYc1": "TYc1"})
    assert set(result) == {"ZN", "TYc1"}
    assert "Instrument" not in result["ZN"]
    assert "Instrument" not in _split_multi_ric_response(data, {"ZN": "TYc1"})["ZN"]


def test_pipeline_rejects_unverified_expiry_rolls_before_fetching():
    p = pipeline(continuous=True, roll_method=RollMethod.EXPIRY)
    with patch("lseg_toolkit.timeseries.pipeline.fetch_futures") as fetch:
        results = p._extract_futures()
    assert not results[0].success
    assert "verified exchange expiry metadata" in results[0].error
    fetch.assert_not_called()


def test_missing_required_chain_member_fails_before_storage():
    p = pipeline(continuous=True)
    with (
        patch(
            "lseg_toolkit.timeseries.pipeline.get_bond_contract_chain",
            return_value=["TYZ25^2", "TYH26^2", "TYM26^2"],
        ),
        patch(
            "lseg_toolkit.timeseries.pipeline.fetch_futures",
            return_value={"TYZ25^2": frame(), "TYM26^2": frame()},
        ),
        patch.object(p, "_build_and_store_continuous") as build,
    ):
        results = p._extract_futures()
    assert not results[0].success
    assert "TYH26^2" in results[0].error
    build.assert_not_called()


def test_missing_optional_next_quarter_does_not_fail():
    p = pipeline(continuous=True)
    with (
        patch(
            "lseg_toolkit.timeseries.pipeline.get_bond_contract_chain",
            return_value=["TYZ25^2", "TYH26^2", "TYM26^2"],
        ),
        patch(
            "lseg_toolkit.timeseries.pipeline.fetch_futures",
            return_value={"TYZ25^2": frame(), "TYH26^2": frame()},
        ),
        patch.object(p, "_build_and_store_continuous", return_value=success()),
    ):
        results = p._extract_futures()
    assert results[0].success


def test_live_and_future_contracts_do_not_have_expired_suffix():
    assert get_bond_contract_chain(
        "ZN", date(2026, 9, 1), date(2026, 9, 9), as_of=date(2026, 9, 10)
    ) == ["TYU26", "TYZ26"]


def test_disconnected_volume_roll_chain_is_rejected():
    from lseg_toolkit.exceptions import RollCalculationError
    from lseg_toolkit.timeseries.rolling import build_continuous

    dates = pd.date_range("2026-01-05", periods=3)
    data = {
        "TYH26": pd.DataFrame({"close": [100] * 3, "volume": [100] * 3}, index=dates),
        "TYM26": pd.DataFrame({"close": [101] * 3, "volume": [10] * 3}, index=dates),
        "TYU26": pd.DataFrame({"close": [102] * 3, "volume": [5, 20, 30]}, index=dates),
    }
    # H never crosses to M, but M crosses to U. Starting at M would silently
    # discard H and misidentify the front contract.
    with pytest.raises(RollCalculationError, match="Disconnected roll chain"):
        build_continuous(data)


def test_truncated_continuous_history_is_rejected_before_storage():
    p = pipeline(continuous=True)
    front = pd.DataFrame(
        {"close": [100], "volume": [100]}, index=pd.to_datetime(["2026-01-05"])
    )
    back = pd.DataFrame(
        {"close": [101, 101], "volume": [1, 100]},
        index=pd.to_datetime(["2026-01-05", "2026-01-06"]),
    )
    # With no observed crossover, the old implementation returned only H's
    # first day, called storage, and reported success despite a missing tail.
    with (
        patch.object(p, "_store_timeseries", return_value=success()) as store,
        patch("lseg_toolkit.timeseries.pipeline.get_connection") as connection,
    ):
        result = p._build_and_store_continuous("ZN", {"TYH26": front, "TYM26": back})
    assert not result.success
    assert "drops observed dates" in result.error
    store.assert_not_called()
    connection.assert_not_called()


@pytest.mark.parametrize("symbol", ["ZN", "TYc1"])
def test_missing_optional_contract_cannot_hide_closed_session_holes(symbol):
    p = pipeline(symbols=[symbol], continuous=True)
    p.config.start_date = date(2026, 1, 5)
    p.config.end_date = date(2026, 1, 7)
    front = pd.DataFrame(
        {"close": [100.0], "volume": [100.0]}, index=pd.to_datetime(["2026-01-05"])
    )
    with (
        patch.object(p, "_store_timeseries", return_value=success()) as store,
        patch("lseg_toolkit.timeseries.pipeline.get_connection") as connection,
    ):
        result = p._build_and_store_continuous(symbol, {"TYH26": front})
    assert not result.success
    assert "missing closed CME sessions" in result.error
    store.assert_not_called()
    connection.assert_not_called()


def test_continuous_history_accepts_holiday_without_a_bar():
    p = pipeline(continuous=True)
    p.config.start_date = date(2025, 8, 28)
    p.config.end_date = date(2025, 9, 3)
    days = pd.to_datetime(["2025-08-28", "2025-08-29", "2025-09-02", "2025-09-03"])
    front = pd.DataFrame({"close": [100.0] * 4, "volume": [100.0] * 4}, index=days)
    with patch.object(p, "_store_timeseries", return_value=success()) as store:
        assert p._build_and_store_continuous("ZN", {"TYZ25": front}).success
    store.assert_called_once()


def test_complete_closed_sessions_store_without_optional_roll():
    p = pipeline(continuous=True)
    p.config.start_date = date(2026, 1, 5)
    p.config.end_date = date(2026, 1, 7)
    front = pd.DataFrame(
        {"close": [100.0] * 3, "volume": [100.0] * 3},
        index=pd.date_range("2026-01-05", periods=3),
    )
    with (
        patch.object(p, "_store_timeseries", return_value=success()) as store,
        patch("lseg_toolkit.timeseries.pipeline.get_connection"),
    ):
        result = p._build_and_store_continuous("ZN", {"TYH26": front})
    assert result.success
    store.assert_called_once()


@pytest.mark.parametrize(
    "rows,event_count,error",
    [
        (3, 1, None),
        (0, 1, "Incomplete save"),
        (2, 1, "Incomplete save"),
        (3, 0, "roll event"),
        (3, None, "event error"),
    ],
)
def test_continuous_writes_are_atomic(rows, event_count, error):
    from lseg_toolkit.timeseries import pipeline as module

    p = pipeline(continuous=True)
    p.config.start_date, p.config.end_date = date(2026, 1, 5), date(2026, 1, 7)
    front = pd.DataFrame(
        {"settle": [100] * 3, "volume": [10, 1, 1]},
        index=pd.date_range("2026-01-05", periods=3),
    )
    back = front.assign(settle=101, volume=5)
    with (
        patch.object(module, "get_connection") as connection,
        patch.object(module, "save_instrument", return_value=42) as register,
        patch.object(module, "save_timeseries", return_value=rows) as save,
        patch.object(module, "save_roll_events", return_value=event_count) as events,
        patch.object(module, "log_extraction") as log,
    ):
        if event_count is None:
            events.side_effect = RuntimeError("event error")
        result = p._build_and_store_continuous("ZN", {"TYH26": front, "TYM26": back})
    connection.assert_called_once()
    context = connection.return_value
    conn = context.__enter__.return_value
    assert register.call_args.args[0] is conn
    assert register.call_args.kwargs["underlying"] == "TY"
    assert register.call_args.kwargs["exchange"] == "CME"
    assert register.call_args.kwargs["symbol"] == "TY_VOLUME_SWITCH_RATIO_ADJUSTED"
    assert register.call_args.kwargs["lseg_ric"] == register.call_args.kwargs["symbol"]
    assert save.call_args.args[:2] == (conn, 42)
    assert save.call_args.args[2].close.notna().all()
    if rows != 3:
        events.assert_not_called()
    else:
        assert events.call_args.args[0] is conn
        assert len(events.call_args.args[2]) == 1
    if error:
        assert not result.success and error in result.error
        assert context.__exit__.call_args.args[0] is not None
        log.assert_not_called()
    else:
        assert result.success and result.roll_events == 1
        assert log.call_args.args[:2] == (conn, result.symbol)
        context.__exit__.assert_called_once_with(None, None, None)


def test_distinct_adjustments_and_cached_calendar():
    from lseg_toolkit.timeseries.enums import ContinuousType

    p = pipeline(continuous=True)
    p.config.start_date = p.config.end_date = date(2026, 1, 2)
    with (
        patch(
            "lseg_toolkit.timeseries.pipeline.treasury_sessions_in_range"
        ) as calendar,
        patch.object(p, "_store_timeseries", return_value=success()) as store,
    ):
        calendar.return_value = frame().index
        for adjustment in (
            ContinuousType.RATIO_ADJUSTED,
            ContinuousType.DIFFERENCE_ADJUSTED,
        ):
            p.config.continuous_type = adjustment
            assert p._build_and_store_continuous("TYc1", {"TYH26": frame()}).success
        assert len({call.kwargs["symbol"] for call in store.call_args_list}) == 2
        calendar.assert_called_once_with(p.config.start_date, p.config.end_date)


@pytest.mark.parametrize("prices", [[None, None], [100, None]])
def test_volume_without_price_cannot_pass_coverage(prices):
    p = pipeline(continuous=True)
    p.config.start_date, p.config.end_date = date(2026, 1, 5), date(2026, 1, 6)
    data = pd.DataFrame(
        {"close": prices, "volume": [1, 2]},
        index=pd.date_range("2026-01-05", periods=2),
    )
    with patch.object(p, "_store_timeseries") as store:
        result = p._build_and_store_continuous("ZN", {"TYH26": data})
    assert not result.success and "missing prices" in result.error
    store.assert_not_called()


@pytest.mark.parametrize("symbol", ["USD1MOIS", "USD1X4F"])
def test_auto_detected_rate_symbols_round_trip(symbol):
    p = pipeline(symbols=[symbol])
    quotes = frame().rename(columns={"close": "rate"})
    with (
        answering({f"{symbol}=": quotes}),
        patch.object(p, "_store_timeseries", return_value=success(symbol)) as store,
    ):
        assert p.run().success_count == 1
    assert store.call_args.kwargs["symbol"] == symbol
    assert store.call_args.kwargs["ric"] == symbol + "="
    assert store.call_args.kwargs["df"].rate.tolist() == [100]


@pytest.mark.parametrize("symbol", ["USD1MOIS", "USD1X4F", "DE10YT", "ZN"])
def test_unsupported_interval_fails_before_request(symbol):
    from lseg_toolkit.timeseries.enums import Granularity

    p = pipeline(
        symbols=[symbol], granularity=Granularity.HOURLY, continuous=symbol == "ZN"
    )
    with (
        patch("lseg_toolkit.timeseries.pipeline.get_client"),
        patch("lseg_toolkit.timeseries.fetch.get_client") as client,
    ):
        result = p.run()
    assert result.failure_count == 1
    assert "daily" in result.results[0].error
    client.assert_not_called()


def test_one_bad_rank_does_not_abort_strip():
    p = pipeline(symbols=["FFc1", "FFc0", "FFc2", "FFc3"])
    with (
        patch("lseg_toolkit.timeseries.pipeline.get_client"),
        patch(
            "lseg_toolkit.timeseries.fed_funds.fetch_fed_funds_daily",
            side_effect=[frame(), DataRetrievalError("bad rank"), frame()],
        ),
        patch.object(
            p, "_store_timeseries", side_effect=lambda **kw: success(kw["symbol"])
        ),
    ):
        results = p.run().results
    assert [item.success for item in results] == [True, False, False, True]
    assert results[2].error == "bad rank"
    assert results[3].symbol == "FF_CONTINUOUS_3"


def test_unsupported_asset_class_explicit_failure():
    from lseg_toolkit.timeseries.enums import AssetClass

    p = pipeline(asset_class=AssetClass.ETF)
    with patch.object(p, "_store_timeseries") as store:
        result = p._extract_generic()[0]
    assert not result.success and "Unsupported asset class" in result.error
    store.assert_not_called()


def test_treasury_futures_root_ending_in_t_is_not_a_yield():
    from lseg_toolkit.timeseries.enums import AssetClass

    assert pipeline()._detect_asset_class(["ZT"]) == AssetClass.BOND_FUTURES


def test_ordinary_futures_register_each_asset_class():
    from lseg_toolkit.timeseries.enums import AssetClass

    expected = {
        "ES": ("ESc1", AssetClass.INDEX_FUTURES),
        "ESc1": ("ESc1", AssetClass.INDEX_FUTURES),
        "6E": ("UROc1", AssetClass.FX_FUTURES),
        "CL": ("CLc1", AssetClass.COMMODITY_FUTURES),
        "ZN": ("TYc1", AssetClass.BOND_FUTURES),
        "SOFR_3M": ("SRAc1", AssetClass.STIR_FUTURES),
    }
    p = pipeline(symbols=list(expected))
    with (
        answering({ric: frame() for ric, _ in expected.values()}),
        patch("lseg_toolkit.timeseries.pipeline.get_connection"),
        patch(
            "lseg_toolkit.timeseries.pipeline.save_instrument", return_value=1
        ) as register,
        patch("lseg_toolkit.timeseries.pipeline.save_timeseries", return_value=1),
        patch("lseg_toolkit.timeseries.pipeline.log_extraction"),
    ):
        assert all(r.success for r in p._extract_futures())
    assert {
        call.kwargs["symbol"]: (call.kwargs["lseg_ric"], call.kwargs["asset_class"])
        for call in register.call_args_list
    } == expected


def test_historical_treasury_uses_expanded_calendar():
    p = pipeline(continuous=True)
    p.config.start_date = p.config.end_date = date(2000, 1, 4)
    history = frame().set_axis(pd.to_datetime(["2000-01-04"]))
    with patch.object(p, "_store_timeseries", return_value=success()) as store:
        result = p._build_and_store_continuous("ZN", {"TYH00^0": history})
    assert result.success, result.error
    store.assert_called_once()


@pytest.mark.parametrize("interval", ["daily", "hourly"])
def test_pipeline_batches_ff_strip_and_preserves_symbol_order(interval):
    from lseg_toolkit.timeseries.enums import Granularity

    rics = [f"FFc{i}" for i in range(1, 13)]
    p = pipeline(symbols=rics, granularity=Granularity(interval))
    field = "SETTLE" if interval == "daily" else "TRDPRC_1"
    with (
        patch("lseg_toolkit.timeseries.pipeline.get_client") as client,
        patch.object(
            p, "_store_timeseries", side_effect=lambda **kw: success(kw["symbol"])
        ) as store,
    ):
        history = client.return_value.get_history
        history.return_value = pd.DataFrame(
            {(ric, field): [95.0, 96.0] for ric in rics},
            index=pd.to_datetime(["2025-11-30", "2025-12-01"]),
        )
        results = p._extract_stir_futures()
    assert len(results) == 12 and all(item.success for item in results)
    history.assert_called_once()
    request = history.call_args.kwargs
    assert request["rics"] == rics
    assert request["start"] == (
        "2025-11-30" if interval == "daily" else "2025-12-01T00:00:00Z"
    )
    assert request["end"] == (
        "2026-01-31" if interval == "daily" else "2026-01-31T23:59:59Z"
    )
    assert [call.kwargs["ric"] for call in store.call_args_list] == rics
    assert all(
        call.kwargs["df"].close.tolist() == [96.0] for call in store.call_args_list
    )


def test_ff_strip_failed_individual_retry_retains_successful_rank():
    p = pipeline(symbols=["FFc1", "FFc2"])
    with (
        patch("lseg_toolkit.timeseries.pipeline.get_client") as client,
        patch.object(
            p, "_store_timeseries", side_effect=lambda **kw: success(kw["symbol"])
        ) as store,
    ):
        history = client.return_value.get_history
        history.side_effect = [
            pd.DataFrame(
                {("FFc1", "SETTLE"): [95.0]}, index=pd.to_datetime(["2025-12-01"])
            ),
            DataRetrievalError("missing rank"),
        ]
        results = p._extract_stir_futures()
    assert [c.kwargs["rics"] for c in history.call_args_list] == [
        ["FFc1", "FFc2"],
        "FFc2",
    ]
    assert all(c.kwargs["raise_on_none"] for c in history.call_args_list)
    store.assert_called_once()
    assert results[0].success and not results[1].success
    assert results[1].error == "missing rank"
