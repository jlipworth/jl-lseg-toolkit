"""Tests for Fed Funds extraction session-date and labeling behavior."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

import pandas as pd

from lseg_toolkit.timeseries.calendars import get_lseg_cme_session_date
from lseg_toolkit.timeseries.enums import DataShape, Granularity
from lseg_toolkit.timeseries.fed_funds.extraction import (
    fetch_fed_funds_daily,
    fetch_fed_funds_hourly,
    fetch_fed_funds_strip,
    prepare_for_storage,
)
from lseg_toolkit.timeseries.fed_funds.roll_detection import (
    _get_expected_roll_date,
    get_expected_roll_dates,
)
from lseg_toolkit.timeseries.storage import writer
from lseg_toolkit.timeseries.storage.writer import save_timeseries


class TestFedFundsSessionDate:
    """Test observed CME/LSEG session-date boundaries."""

    def test_get_lseg_cme_session_date_boundary_cases(self):
        """Observed hard cuts should map to the next session date."""
        assert get_lseg_cme_session_date(pd.Timestamp("2025-09-30 21:00:00")) == date(
            2025, 9, 30
        )
        assert get_lseg_cme_session_date(pd.Timestamp("2025-09-30 23:00:00")) == date(
            2025, 10, 1
        )
        assert get_lseg_cme_session_date(pd.Timestamp("2025-11-02 22:00:00")) == date(
            2025, 11, 3
        )
        assert get_lseg_cme_session_date(pd.Timestamp("2026-01-01 22:00:00")) == date(
            2026, 1, 2
        )

    def test_roll_detection_uses_holiday_aware_roll_dates(self):
        """Roll detection should use CME holiday-aware session dates."""
        assert _get_expected_roll_date(date(2025, 9, 15)) == date(2025, 9, 1)
        assert _get_expected_roll_date(date(2026, 1, 15)) == date(2026, 1, 2)

        expected = get_expected_roll_dates(date(2025, 12, 1), date(2026, 1, 31))
        assert expected == [date(2025, 12, 1), date(2026, 1, 2)]


class TestFedFundsExtraction:
    """Test contract labeling and storage prep."""

    def test_fetch_fed_funds_daily_adds_session_date_and_contracts(self):
        client = MagicMock()
        client.get_history.return_value = pd.DataFrame(
            {
                "SETTLE": [95.7750, 95.9225],
                "OPINT_1": [100, 110],
                "ACVOL_UNS": [10, 11],
            },
            index=pd.to_datetime(["2025-09-30", "2025-10-01"]),
        )

        df = fetch_fed_funds_daily(client, "2025-09-30", "2025-10-01")

        assert list(df["session_date"]) == [date(2025, 9, 30), date(2025, 10, 1)]
        assert list(df["source_contract"]) == ["FFU25", "FFV25"]
        assert list(df["close"]) == list(df["settle"])

    def test_fetch_fed_funds_hourly_labels_by_session_date_not_utc_date(self):
        client = MagicMock()
        client.get_history.return_value = pd.DataFrame(
            {
                "BID": [95.7750, 95.9200],
                "ASK": [95.7775, 95.9225],
                "TRDPRC_1": [95.7750, 95.9225],
                "HIGH_1": [95.7800, 95.9300],
                "LOW_1": [95.7700, 95.9150],
            },
            index=pd.to_datetime(["2025-09-30 21:00:00", "2025-09-30 23:00:00"]),
        )

        df = fetch_fed_funds_hourly(client, "2025-09-30", "2025-10-01")

        assert list(df["session_date"]) == [date(2025, 9, 30), date(2025, 10, 1)]
        assert list(df["source_contract"]) == ["FFU25", "FFV25"]
        assert df.iloc[1]["source_contract"] != "FFU25"
        assert list(df["close"]) == list(df["mid"])

    def test_fetch_fed_funds_hourly_drops_rows_without_usable_close(self):
        client = MagicMock()
        client.get_history.return_value = pd.DataFrame(
            {
                "BID": [pd.NA, 95.9200],
                "ASK": [pd.NA, 95.9225],
                "TRDPRC_1": [pd.NA, 95.9225],
                "HIGH_1": [pd.NA, 95.9300],
                "LOW_1": [pd.NA, 95.9150],
            },
            index=pd.to_datetime(["2025-09-30 21:00:00", "2025-09-30 23:00:00"]),
        )

        df = fetch_fed_funds_hourly(client, "2025-09-30", "2025-10-01")

        assert len(df) == 1
        assert list(df["source_contract"]) == ["FFV25"]
        assert list(df["close"]) == [95.92125]

    def test_fetch_fed_funds_daily_rank_two_labels_second_contract(self):
        client = MagicMock()
        client.get_history.return_value = pd.DataFrame(
            {
                "SETTLE": [95.7750, 95.9225],
                "OPINT_1": [100, 110],
                "ACVOL_UNS": [10, 11],
            },
            index=pd.to_datetime(["2025-09-30", "2025-10-01"]),
        )

        df = fetch_fed_funds_daily(client, "2025-09-30", "2025-10-01", rank=2)

        client.get_history.assert_called_once()
        assert client.get_history.call_args.kwargs["rics"] == "FFc2"
        assert list(df["source_contract"]) == ["FFV25", "FFX25"]

    def test_fetch_fed_funds_strip_fetches_multiple_ranks(self):
        client = MagicMock()
        client.get_history.return_value = pd.DataFrame(
            {(f"FFc{rank}", "SETTLE"): [95.0 + rank / 10] for rank in range(12, 0, -1)},
            index=pd.to_datetime(["2025-09-30"]),
        )
        result = fetch_fed_funds_strip(client, "2025-09-30", "2025-09-30")
        expected = [f"FFc{rank}" for rank in range(1, 13)]
        client.get_history.assert_called_once()
        assert client.get_history.call_args.kwargs["rics"] == expected
        assert list(result) == expected
        assert result["FFc3"].iloc[0]["source_contract"] == "FFX25"
        assert result["FFc12"].iloc[0]["close"] == 96.2

    def test_hourly_strip_separates_stacked_ranks_by_session(self):
        client = MagicMock()
        client.get_history.return_value = pd.DataFrame(
            {
                "Instrument": ["FFc2", "FFc1"],
                "BID": [95, None],
                "ASK": [97, None],
                "TRDPRC_1": [93, 94],
            },
            index=pd.to_datetime(["2025-09-30 23:00"] * 2),
        )
        result = fetch_fed_funds_strip(
            client, "2025-09-30", "2025-10-01", [1, 2], "hourly"
        )
        client.get_history.assert_called_once()
        assert client.get_history.call_args.kwargs["interval"] == "hourly"
        assert result["FFc1"].iloc[0]["implied_rate"] == 6
        assert result["FFc2"].iloc[0]["implied_rate"] == 4
        assert result["FFc2"].iloc[0]["source_contract"] == "FFX25"

    def test_strip_retries_only_missing_rank(self):
        client = MagicMock()
        client.get_history.side_effect = [
            pd.DataFrame(
                {("FFc1", "SETTLE"): [95]}, index=pd.to_datetime(["2025-09-30"])
            ),
            pd.DataFrame(),
        ]
        result = fetch_fed_funds_strip(client, "2025-09-30", "2025-09-30", [1, 2])
        assert client.get_history.call_args.kwargs["rics"] == "FFc2"
        assert result["FFc2"].empty
        assert result["FFc1"]["close"].tolist() == [95]

    def test_strip_retries_rejected_batch_and_propagates_rank_failure(self):
        import pytest

        from lseg_toolkit.exceptions import DataRetrievalError

        client = MagicMock()
        client.get_history.side_effect = [
            DataRetrievalError("batch rejected"),
            pd.DataFrame(),
            DataRetrievalError("FFc2 unavailable"),
        ]
        with pytest.raises(DataRetrievalError, match="FFc2 unavailable"):
            fetch_fed_funds_strip(client, "2025-09-30", "2025-09-30", [1, 2])
        assert [call.kwargs["rics"] for call in client.get_history.call_args_list] == [
            ["FFc1", "FFc2"],
            "FFc1",
            "FFc2",
        ]

    def test_fetch_fed_funds_daily_preserves_december_contract_through_month_end(self):
        client = MagicMock()
        client.get_history.return_value = pd.DataFrame(
            {
                "SETTLE": [96.10, 96.12, 96.20],
                "OPINT_1": [100, 110, 120],
                "ACVOL_UNS": [10, 11, 12],
            },
            index=pd.to_datetime(["2025-12-01", "2025-12-31", "2026-01-02"]),
        )

        df = fetch_fed_funds_daily(client, "2025-12-01", "2026-01-02")

        assert list(df["source_contract"]) == ["FFZ25", "FFZ25", "FFF26"]

    def test_prepare_for_storage_keeps_session_date_and_localizes_ts(self):
        df = pd.DataFrame(
            {
                "mid": [95.92125],
                "close": [95.92125],
                "session_date": [date(2025, 10, 1)],
                "source_contract": ["FFX25"],
                "implied_rate": [4.07875],
            },
            index=pd.to_datetime(["2025-09-30 23:00:00"]),
        )

        result = prepare_for_storage(df, instrument_id=123, granularity="hourly")

        assert "session_date" in result.columns
        assert result.loc[0, "session_date"] == date(2025, 10, 1)
        assert result.loc[0, "ts"].tzinfo is not None
        assert result.loc[0, "close"] == result.loc[0, "mid"]


class TestFedFundsStorageWriter:
    """Test OHLCV writer support for session_date."""

    def test_save_timeseries_writes_session_date(self, monkeypatch):
        captured: dict[str, object] = {}

        def fake_copy_with_upsert(_conn, table, columns, buffer, conflict_columns):
            captured["table"] = table
            captured["columns"] = columns
            captured["payload"] = buffer.getvalue()
            captured["conflict_columns"] = conflict_columns
            return buffer.getvalue().count("\n")

        monkeypatch.setattr(writer, "_copy_with_upsert", fake_copy_with_upsert)

        mock_conn = MagicMock()
        df = pd.DataFrame(
            {
                "close": [95.92125],
                "mid": [95.92125],
                "session_date": [date(2025, 10, 1)],
                "source_contract": ["FFX25"],
            },
            index=pd.to_datetime(["2025-09-30 23:00:00"]),
        )

        rows = save_timeseries(
            mock_conn,
            1,
            df,
            Granularity.HOURLY,
            data_shape=DataShape.OHLCV,
        )

        assert rows == 1
        assert captured["table"] == "timeseries_ohlcv"
        assert "session_date" in captured["columns"]
        assert "2025-10-01" in captured["payload"]
        assert "FFX25" in captured["payload"]


def test_hourly_midpoint_prefers_quotes_then_trade_per_row():
    client = MagicMock()
    client.get_history.return_value = pd.DataFrame(
        {
            "BID": [95.1, 95.2, None, None],
            "ASK": [95.3, None, None, None],
            "TRDPRC_1": [95.0, 95.4, 95.5, None],
        },
        index=pd.date_range("2025-09-30 21:00", periods=4, freq="h"),
    )
    result = fetch_fed_funds_hourly(client, "2025-09-30", "2025-10-01")
    assert result.close.round(3).tolist() == [95.2, 95.4, 95.5]
    assert result.implied_rate.round(3).tolist() == [4.8, 4.6, 4.5]
    assert result.source_contract.tolist() == ["FFU25", "FFV25", "FFV25"]


def test_rank_bounds_round_trip():
    import pytest

    from lseg_toolkit.timeseries.fed_funds import (
        get_ff_continuous_symbol,
        parse_ff_continuous_rank,
    )

    for rank in (1, 12, 99):
        assert parse_ff_continuous_rank(get_ff_continuous_symbol(rank)) == rank
        assert parse_ff_continuous_rank(f"FFc{rank}") == rank
    for rank in (0, -1, 100):
        assert parse_ff_continuous_rank(f"FF_CONTINUOUS_{rank}") is None
        assert parse_ff_continuous_rank(f"FFc{rank}") is None
        with pytest.raises(ValueError):
            get_ff_continuous_symbol(rank)


def test_label_callback_runs_once_per_session_date():
    from lseg_toolkit.timeseries.rolling import label_continuous_data

    dates = [date(2025, 9, 30)] * 2 + [date(2025, 10, 1)] * 4
    callback = MagicMock(side_effect=lambda day: day.isoformat())
    frame = pd.DataFrame(
        {"session_date": dates},
        index=pd.date_range("2025-09-30 20:00", periods=6, freq="h"),
    )
    result = label_continuous_data(frame, callback)
    assert result.source_contract.tolist() == [day.isoformat() for day in dates]
    assert callback.call_count == 2


def test_roll_detection_uses_sorted_sessions_and_fractional_return():
    from lseg_toolkit.timeseries.fed_funds import (
        detect_roll_discontinuities,
        validate_roll_assumptions,
    )

    data = pd.DataFrame(
        {
            "settle": [95, 95.03, 95.09],
            "session_date": [date(2025, 9, 30), date(2025, 9, 30), date(2025, 10, 1)],
        },
        index=pd.date_range("2025-09-30 20:00", periods=3, freq="h", tz="UTC"),
    ).iloc[::-1]
    detected = detect_roll_discontinuities(data)
    assert len(detected) == 1
    assert detected[0].roll_date == date(2025, 10, 1)
    assert detected[0].price_before == 95.03 and detected[0].price_after == 95.09
    assert detected[0].is_validated
    assert detect_roll_discontinuities(data, threshold_pct=0.05) == []
    assert len(detect_roll_discontinuities(data, threshold_pct=0.0001)) == 2
    assert validate_roll_assumptions(data)["match_rate"] == 1.0


def test_roll_matches_nearest_unique_observation_within_tolerance():
    from lseg_toolkit.timeseries.fed_funds import RollDiscontinuity, compare_roll_dates

    def disc(day):
        return RollDiscontinuity(
            date(2025, 10, day), 95, 96, 1, 1 / 95, None, None, False
        )

    expected = [date(2025, 10, day) for day in (20, 6, 2)]
    observations = [disc(22), disc(5), disc(21), disc(21)]
    result = compare_roll_dates(observations, expected, tolerance_days=3)
    assert result["matched"] == [
        (expected[1], observations[1]),
        (expected[0], observations[2]),
    ]
    assert result["missed"] == [expected[2]]
    assert result["unexpected"] == [observations[3], observations[0]]


def test_roll_validation_fills_all_null_daily_session_dates():
    from lseg_toolkit.timeseries.fed_funds.roll_detection import (
        validate_roll_assumptions,
    )

    frame = pd.DataFrame(
        {"settle": [95.25, 95.0], "session_date": [None, None]},
        index=pd.to_datetime(["2025-10-01", "2025-09-30"], utc=True),
    )
    result = validate_roll_assumptions(frame)
    assert result["start_date"] == date(2025, 9, 30)
    assert result["end_date"] == date(2025, 10, 1)
    assert result["matched"] == result["expected_rolls"] == 1
    assert frame.session_date.isna().all()


def test_roll_validation_fills_missing_hourly_labels_before_sorting():
    from lseg_toolkit.timeseries.fed_funds.roll_detection import (
        detect_roll_discontinuities,
        validate_roll_assumptions,
    )

    frame = pd.DataFrame(
        {"close": [95.25, 95.0], "session_date": [None, date(2025, 9, 30)]},
        index=pd.to_datetime(["2025-09-30 22:00", "2025-09-30 21:00"], utc=True),
    )
    (roll,) = detect_roll_discontinuities(frame, "close")
    assert roll.roll_date == date(2025, 10, 1)
    assert roll.price_change == 0.25
    result = validate_roll_assumptions(frame, "close")
    assert result["end_date"] == date(2025, 10, 1)
    assert result["matched"] == result["expected_rolls"] == 1
