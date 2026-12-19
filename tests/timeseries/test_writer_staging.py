"""Staging SQL must remain isolated to its own database session."""

import io
from unittest.mock import MagicMock

import pytest

from lseg_toolkit.timeseries.storage.writer import _copy_with_upsert


@pytest.mark.parametrize("columns", [["id", "value"], ["id"]])
def test_upsert_uses_transaction_scoped_temporary_staging(columns):
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    assert (
        _copy_with_upsert(
            conn, "timeseries_rate", columns, io.StringIO("1\t2\n"), ["id"]
        )
        == 1
    )
    statements = [call.args[0].as_string() for call in cursor.execute.call_args_list]
    assert statements[0] == 'DROP TABLE IF EXISTS "pg_temp"."_staging_timeseries_rate"'
    assert 'CREATE TEMP TABLE "pg_temp"."_staging_timeseries_rate"' in statements[1]
    assert "ON COMMIT DROP" in statements[1]
    assert "UNLOGGED" not in statements[1]
    assert 'FROM "pg_temp"."_staging_timeseries_rate"' in statements[2]
    copy_sql = cursor.copy.call_args.args[0].as_string()
    assert 'COPY "pg_temp"."_staging_timeseries_rate"' in copy_sql
    conn.transaction.assert_called_once_with()


def test_repeated_batches_refresh_only_their_session_staging():
    conn = MagicMock()
    for _ in range(2):
        _copy_with_upsert(conn, "timeseries_rate", ["id"], io.StringIO("1\n"), ["id"])
    cursor = conn.cursor.return_value.__enter__.return_value
    statements = [call.args[0].as_string() for call in cursor.execute.call_args_list]
    assert statements[0] == statements[3]
    assert '"pg_temp"' in statements[3]


def test_empty_upsert_does_not_create_staging():
    conn = MagicMock()
    assert (
        _copy_with_upsert(conn, "timeseries_rate", ["id"], io.StringIO(), ["id"]) == 0
    )
    conn.cursor.assert_not_called()
    conn.transaction.assert_not_called()


def test_copy_escape_and_nulls():
    import numpy as np
    import pandas as pd

    from lseg_toolkit.timeseries.storage.writer import _format_copy_value

    for value in (None, np.nan, np.float32("nan"), pd.NA, pd.NaT):
        assert _format_copy_value(value) == r"\N"
    assert _format_copy_value(r"\N") == r"\\N"
    assert _format_copy_value("a\\b\tc\nd\re") == r"a\\b\tc\nd\re"


def test_duplicate_key_across_chunks_and_insert_only(monkeypatch):
    import pandas as pd

    from lseg_toolkit.timeseries.enums import DataShape
    from lseg_toolkit.timeseries.storage import save_timeseries

    monkeypatch.setenv("TSDB_BATCH_SIZE", "1")
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.rowcount = 1
    df = pd.DataFrame(
        {
            "rate": [1, 2, 3],
            "side": ["stale", pd.NA, r"\N"],
            "reference_rate": ["old", "a\tb", "d\ne"],
        },
        index=pd.to_datetime(
            [
                "2025-01-01 00:00:00.000000001",
                "2025-01-02 00:00:00.000000000",
                "2025-01-01 00:00:00.000000999",
            ]
        ),
    )
    assert save_timeseries(conn, 42, df, data_shape=DataShape.RATE, upsert=False) == 1
    cursor.copy.assert_called_once()
    writes = cursor.copy.return_value.__enter__.return_value.write.call_args_list
    assert len(writes) == 2
    assert writes[0].args[0].endswith("a\\tb\t\\N\n")
    assert writes[1].args[0].endswith("d\\ne\t\\\\N\n")
    statement = cursor.execute.call_args.args[0].as_string()
    assert (
        '"pg_temp"' in statement
        and "ON CONFLICT" in statement
        and "DO NOTHING" in statement
    )


def test_fixing_dedup_uses_utc_date():
    import pandas as pd

    from lseg_toolkit.timeseries.enums import DataShape
    from lseg_toolkit.timeseries.storage import save_timeseries

    conn = MagicMock()
    df = pd.DataFrame(
        {"value": [4, 5]},
        index=pd.to_datetime(["2025-12-31 23:00", "2026-01-01 01:00"]).tz_localize(
            "US/Eastern"
        ),
    )
    assert save_timeseries(conn, 42, df, data_shape=DataShape.FIXING) == 1
    cursor = conn.cursor.return_value.__enter__.return_value
    assert (
        cursor.copy.return_value.__enter__.return_value.write.call_args.args[0]
        == "42\t2026-01-01\t5\t\\N\n"
    )
