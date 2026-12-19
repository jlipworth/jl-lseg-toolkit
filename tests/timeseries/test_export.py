"""
Unit tests for the Parquet export module.

Tests schema definitions, export functions, and partitioning.
These tests use temporary files and don't require LSEG Workspace.
"""

from unittest.mock import MagicMock, patch

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from lseg_toolkit.timeseries.enums import Granularity
from lseg_toolkit.timeseries.export import (
    INSTRUMENT_SCHEMA,
    OHLCV_DAILY_SCHEMA,
    OHLCV_INTRADAY_SCHEMA,
    ROLL_EVENTS_SCHEMA,
)

from .conftest import make_mock_conn, make_ohlcv


class TestSchemaDefinitions:
    """Test PyArrow schema definitions."""

    def test_ohlcv_daily_schema_fields(self):
        """Daily OHLCV schema should have expected fields."""
        field_names = [f.name for f in OHLCV_DAILY_SCHEMA]

        assert "date" in field_names
        assert "open" in field_names
        assert "high" in field_names
        assert "low" in field_names
        assert "close" in field_names
        assert "volume" in field_names
        assert "settle" in field_names

    def test_ohlcv_daily_schema_types(self):
        """Daily OHLCV schema should have correct types."""
        type_map = {f.name: f.type for f in OHLCV_DAILY_SCHEMA}

        assert type_map["date"] == pa.date32()
        assert type_map["open"] == pa.float64()
        assert type_map["close"] == pa.float64()
        assert type_map["volume"] == pa.float64()

    def test_ohlcv_intraday_schema_has_timestamp(self):
        """Intraday schema should use timestamp instead of date."""
        field_names = [f.name for f in OHLCV_INTRADAY_SCHEMA]
        type_map = {f.name: f.type for f in OHLCV_INTRADAY_SCHEMA}

        assert "timestamp" in field_names
        assert "date" not in field_names
        assert type_map["timestamp"] == pa.timestamp("us")

    def test_instrument_schema_fields(self):
        """Instrument schema should have expected fields."""
        field_names = [f.name for f in INSTRUMENT_SCHEMA]

        assert "id" in field_names
        assert "symbol" in field_names
        assert "name" in field_names
        assert "asset_class" in field_names
        assert "lseg_ric" in field_names

    def test_roll_events_schema_fields(self):
        """Roll events schema should have expected fields."""
        field_names = [f.name for f in ROLL_EVENTS_SCHEMA]

        assert "symbol" in field_names
        assert "roll_date" in field_names
        assert "from_contract" in field_names
        assert "to_contract" in field_names
        assert "adjustment_factor" in field_names


class TestWriteParquet:
    """Test Parquet file writing."""

    def test_write_parquet_creates_file(self, tmp_path):
        """_write_parquet should create a valid Parquet file."""
        from lseg_toolkit.timeseries.export import _write_parquet

        file_path = tmp_path / "test.parquet"

        df = make_ohlcv(
            pd.date_range("2024-01-01", periods=2, name="date"),
            price=[100.0, 101.0],
            close=[100.5, 101.5],
            volume=[1000.0, 1100.0],
        )

        _write_parquet(df, file_path, Granularity.DAILY)

        assert file_path.exists()

        # Verify can be read back
        read_df = pq.read_table(file_path).to_pandas()
        assert len(read_df) == 2
        assert "close" in read_df.columns

        metadata = pq.read_metadata(file_path)
        assert metadata.num_row_groups > 0
        for i in range(metadata.num_row_groups):
            group = metadata.row_group(i)
            assert all(
                group.column(j).compression == "SNAPPY"
                for j in range(group.num_columns)
            )


class TestExportSymbol:
    """Test single symbol export convenience function."""

    @patch("lseg_toolkit.timeseries.export.export_to_parquet")
    def test_export_symbol_calls_export(self, mock_export, tmp_path):
        """export_symbol should call export_to_parquet with correct params."""
        from lseg_toolkit.timeseries.export import export_symbol

        mock_export.return_value = [tmp_path / "ZN.parquet"]

        result = export_symbol(
            db_path=None,
            symbol="ZN",
            output_dir=tmp_path,
        )

        assert result == tmp_path / "ZN.parquet"
        mock_export.assert_called_once()

        # Verify partition_by_year=False was passed
        call_kwargs = mock_export.call_args.kwargs
        assert call_kwargs.get("partition_by_year") is False
        assert call_kwargs.get("symbol") == "ZN"

    @patch("lseg_toolkit.timeseries.export.export_to_parquet")
    def test_export_symbol_raises_on_no_data(self, mock_export, tmp_path):
        """export_symbol should raise StorageError if no data exported."""
        from lseg_toolkit.exceptions import StorageError
        from lseg_toolkit.timeseries.export import export_symbol

        mock_export.return_value = []  # No files created

        with pytest.raises(StorageError) as exc_info:
            export_symbol(
                db_path=None,
                symbol="INVALID",
                output_dir=tmp_path,
            )

        assert "No data to export" in str(exc_info.value)


@pytest.mark.parametrize("granularity", [Granularity.DAILY, Granularity.HOURLY])
def test_export_preserves_quote_fields_and_time_key(tmp_path, granularity):
    from lseg_toolkit.timeseries.export import _write_parquet

    frame = pd.DataFrame(
        {"bid": [1.1, 1.2], "ask": [1.2, 1.3]},
        index=pd.date_range("2026-01-02 10:00", periods=2, freq="h", tz="UTC"),
    )
    target = tmp_path / "quotes.parquet"
    _write_parquet(frame, target, granularity)
    actual = pq.read_table(target).to_pandas()
    time_key = "date" if granularity == Granularity.DAILY else "timestamp"
    assert actual.columns.tolist() == [time_key, "bid", "ask"]
    assert actual.bid.tolist() == [1.1, 1.2]
    assert not actual[time_key].isna().any()
    assert frame.index.name is None
    if granularity == Granularity.HOURLY:
        assert actual.timestamp.iloc[0] == pd.Timestamp("2026-01-02 10:00")


def test_export_failed_write_preserves_previous_file(tmp_path):
    from lseg_toolkit.timeseries.export import _write_parquet

    target = tmp_path / "quotes.parquet"
    target.write_bytes(b"previous complete file")
    frame = pd.DataFrame({"close": [1.0]}, index=pd.to_datetime(["2026-01-02"]))
    with (
        patch(
            "lseg_toolkit.timeseries.export.pq.write_table",
            side_effect=OSError("disk full"),
        ),
        pytest.raises(OSError, match="disk full"),
    ):
        _write_parquet(frame, target, Granularity.DAILY)
    assert target.read_bytes() == b"previous complete file"
    assert list(tmp_path.iterdir()) == [target]


def test_export_metadata_empty_files_really_exist(tmp_path):
    from lseg_toolkit.timeseries.export import export_metadata

    with patch("lseg_toolkit.timeseries.export.get_connection") as connection:
        conn, cursor = make_mock_conn()
        connection.return_value.__enter__.return_value = conn
        cursor.fetchmany.return_value = []
        paths = export_metadata(output_dir=str(tmp_path))
    assert {"instruments", "roll_events"} <= paths.keys()
    for path in paths.values():
        assert path.is_file()
        assert pq.read_table(path).num_rows == 0


def test_export_passes_config_and_escapes_symbol_path(tmp_path):
    from lseg_toolkit.timeseries.config import DatabaseConfig
    from lseg_toolkit.timeseries.export import export_to_parquet

    config = DatabaseConfig()
    frame = pd.DataFrame({"rate": [3.0]}, index=pd.to_datetime(["2026-01-02"]))
    with (
        patch("lseg_toolkit.timeseries.export.get_connection") as connection,
        patch(
            "lseg_toolkit.timeseries.export.get_instrument",
            return_value={"symbol": "../../escape", "asset_class": "ois"},
        ),
        patch(
            "lseg_toolkit.timeseries.export.load_timeseries", return_value=frame
        ) as load,
    ):
        paths = export_to_parquet(
            output_dir=str(tmp_path), symbol="../../escape", config=config
        )
    connection.assert_called_once_with(config=config, db_path=None)
    assert len(paths) == 1
    assert paths[0].is_relative_to(tmp_path)
    assert "%2F" in paths[0].name
    assert load.call_args.args[1] == "../../escape"


def test_intraday_export_intervals_do_not_overwrite(tmp_path):
    from lseg_toolkit.timeseries.export import _export_instrument

    frame = pd.DataFrame({"bid": [1.1]}, index=pd.to_datetime(["2026-01-02 10:00"]))
    instrument = {"symbol": "EURUSD", "asset_class": "fx_spot"}
    with patch("lseg_toolkit.timeseries.export.load_timeseries", return_value=frame):
        minute = _export_instrument(
            MagicMock(), instrument, tmp_path, Granularity.MINUTE_1, None, None, False
        )
        hourly = _export_instrument(
            MagicMock(), instrument, tmp_path, Granularity.HOURLY, None, None, False
        )
    assert minute[0] != hourly[0]
    assert minute[0].is_file() and hourly[0].is_file()


@pytest.mark.parametrize(
    "helper", ["_export_roll_events_metadata", "_export_instruments_metadata"]
)
def test_metadata_failure_is_atomic(tmp_path, helper):
    from lseg_toolkit.timeseries import export

    target = tmp_path / "previous.parquet"
    target.write_bytes(b"previous")
    conn, cursor = make_mock_conn()
    cursor.fetchmany.return_value = []
    with (
        patch.object(export.pq, "write_table", side_effect=OSError("disk full")),
        pytest.raises(OSError),
    ):
        getattr(export, helper)(conn, target)
    assert target.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [target]


def test_utc_year_and_null_column_schema_in_mixed_export(tmp_path):
    from lseg_toolkit.timeseries import export
    from lseg_toolkit.timeseries.enums import DataShape

    instruments = [
        {"id": 7, "symbol": "SOFR", "asset_class": "fixing", "data_shape": "fixing"},
        {"id": 8, "symbol": "OIS", "asset_class": "ois", "data_shape": "rate"},
    ]
    frame = pd.DataFrame(
        {"rate": [2, 3], "bid": [None, 1.0], "side": [None, "ask"]},
        index=pd.to_datetime(["2024-12-31 18:00", "2024-12-31 21:00"]).tz_localize(
            "US/Eastern"
        ),
    )
    with (
        patch.object(export, "get_connection"),
        patch.object(export, "get_instruments", return_value=instruments),
        patch.object(export, "load_timeseries", return_value=frame) as load,
    ):
        intraday = export.export_to_parquet(
            output_dir=str(tmp_path), granularity=Granularity.HOURLY
        )
        load.assert_called_once()
        assert len(intraday) == 1
        assert load.call_args.kwargs == {
            "instrument_id": 8,
            "data_shape": DataShape.RATE,
        }
        daily = export._export_instrument(
            MagicMock(), instruments[1], tmp_path, Granularity.DAILY, None, None, True
        )
    assert [path.parent.name for path in daily] == ["year=2024", "year=2025"]
    schemas = [pq.read_schema(path) for path in daily]
    assert schemas[0] == schemas[1]
    assert schemas[0].field("side").type == pa.string()
    assert schemas[0].field("bid").type == pa.float64()
    assert str(pq.read_table(daily[1]).column("date")[0]) == "2025-01-01"


@pytest.mark.parametrize("daily", [True, False])
def test_streaming_matches_single_frame_across_batches_and_years(tmp_path, daily):
    from unittest.mock import call

    import psycopg

    from lseg_toolkit.timeseries import export
    from lseg_toolkit.timeseries.enums import DataShape
    from lseg_toolkit.timeseries.storage.types import SHAPES

    interval = Granularity.DAILY if daily else Granularity.HOURLY
    index = pd.date_range("2024-12-28 20:00", periods=6, tz="US/Eastern")
    rows = [
        {"ts": stamp, "rate": i, "side": "ask" if i > 1 else None}
        for i, stamp in enumerate(index)
    ]
    conn, cursor = make_mock_conn()
    conn.mock_add_spec(psycopg.Connection)
    cursor.fetchmany.side_effect = [rows[:2], rows[2:4], rows[4:], []]
    instrument = {"id": 7, "symbol": "X/Y", "asset_class": "ois"}
    with (
        patch.object(export, "get_connection") as connect,
        patch.object(export, "get_instrument", return_value=instrument),
        patch.object(export, "load_timeseries", side_effect=AssertionError),
    ):
        connect.return_value.__enter__.return_value = conn
        files = export.export_to_parquet(
            output_dir=str(tmp_path),
            symbol="X/Y",
            granularity=interval,
            chunk_size=2,
        )
    assert conn.cursor.call_args.kwargs["name"]
    cursor.fetchall.assert_not_called()
    assert cursor.fetchmany.call_args_list == [call(2)] * 4
    assert cursor.execute.call_args.args[1] == [7, interval.value]
    assert len(files) == (2 if daily else 1)
    frame = (
        pd.DataFrame(rows)
        .set_index("ts")
        .reindex(columns=SHAPES[DataShape.RATE].fields)
    )
    expected = export._arrow_table(frame, interval)
    actual = pa.concat_tables([pq.ParquetFile(path).read() for path in files])
    assert actual.equals(expected)
    assert all(path.name == "X%2FY.parquet" for path in files)
    if daily:
        assert [path.parent.name for path in files] == ["year=2024", "year=2025"]
        assert [pq.read_metadata(path).num_rows for path in files] == [3, 3]


def test_stream_interruption_preserves_previous_partition(tmp_path):
    import psycopg

    from lseg_toolkit.timeseries import export

    conn, cursor = make_mock_conn()
    conn.mock_add_spec(psycopg.Connection)
    cursor.fetchmany.side_effect = [
        [{"date": pd.Timestamp("2025-01-02").date(), "value": 4.0, "volume": None}],
        OSError("connection lost"),
    ]
    previous = tmp_path / "daily/fixing/year=2025/SOFR.parquet"
    previous.parent.mkdir(parents=True)
    previous.write_bytes(b"complete")
    instrument = {"id": 3, "symbol": "SOFR", "asset_class": "fixing"}
    with pytest.raises(OSError, match="connection lost"):
        export._export_instrument(
            conn, instrument, tmp_path, Granularity.DAILY, None, None, True
        )
    assert cursor.fetchmany.call_args.args == (export._DEFAULT_CHUNK_SIZE,)
    assert previous.read_bytes() == b"complete"
    assert list(previous.parent.iterdir()) == [previous]
    conn.cursor.return_value.__exit__.assert_called_once()


def test_metadata_streams_multiple_batches(tmp_path, mock_db):
    from lseg_toolkit.timeseries import export

    conn, cursor = mock_db
    cursor.fetchmany.side_effect = [[{"id": 1}], [{"id": 2}], []]
    output = tmp_path / "metadata.parquet"
    export._export_instruments_metadata(conn, output)
    result = pq.read_table(output)
    assert result.schema == INSTRUMENT_SCHEMA
    assert result["id"].to_pylist() == [1, 2]
    assert pq.read_metadata(output).num_row_groups == 2
    cursor.fetchall.assert_not_called()
