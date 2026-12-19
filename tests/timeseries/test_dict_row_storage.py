"""Storage readers must use the dictionary rows supplied by get_connection."""

from datetime import date
from unittest.mock import MagicMock

from lseg_toolkit.timeseries.bond_basis.conversion_factor import ConversionFactorFetcher
from lseg_toolkit.timeseries.storage.progress import get_extraction_progress
from lseg_toolkit.timeseries.storage.resolver import SymbolResolver


def connection_with_rows(rows):
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value.fetchall.return_value = rows
    return conn


def test_symbol_preload_reads_dict_rows():
    resolver = SymbolResolver(connection_with_rows([{"symbol": "ZN", "id": 42}]))
    assert resolver.preload() == 1
    assert resolver._cache == {"ZN": 42}


def test_conversion_factor_get_reads_dict_rows():
    record = {
        "bond_cusip": "91282CLW9",
        "conversion_factor": 0.875,
        "source": "manual",
        "effective_date": date(2026, 9, 1),
    }
    assert ConversionFactorFetcher(connection_with_rows([record])).get(1) == [record]


def test_progress_returns_values_not_column_names():
    record = {"id": 7, "instrument": "ZN", "status": "completed"}
    conn = connection_with_rows([record])
    assert get_extraction_progress(conn) == [record]


def test_resolve_many_prioritizes_exact_symbol_and_batches_cache_misses():
    conn = connection_with_rows(
        [
            {"symbol": "ZN", "lseg_ric": "TYc1", "id": 1},
            {"symbol": "TYc1", "lseg_ric": "TYc1", "id": 2},
            {"symbol": "FX", "lseg_ric": "EUR=", "id": 3},
        ]
    )
    resolver = SymbolResolver(conn)
    assert resolver.preload([]) == 0
    conn.cursor.assert_not_called()
    assert resolver.resolve_many(["ZN", "TYc1", "EUR=", "EUR="]) == {
        "ZN": 1,
        "TYc1": 2,
        "EUR=": 3,
    }
    assert resolver.resolve_many(["TYc1"]) == {"TYc1": 2}
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.execute.assert_called_once()
    sql, params = cursor.execute.call_args.args
    assert sql.count("ANY(%s)") == 2
    assert params[0] == params[1] == ["ZN", "TYc1", "EUR="]
