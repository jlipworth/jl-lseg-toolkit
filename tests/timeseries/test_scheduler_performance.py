"""Deterministic query-count regressions, not wall-clock performance assertions."""

from unittest.mock import MagicMock

import pytest

from lseg_toolkit.timeseries.enums import AssetClass, DataShape
from lseg_toolkit.timeseries.scheduler.config import SchedulerConfig
from lseg_toolkit.timeseries.scheduler.jobs import ExtractionJob
from lseg_toolkit.timeseries.scheduler.models import InstrumentSpec


def spec(symbol):
    return InstrumentSpec(
        symbol=symbol,
        ric=symbol,
        asset_class=AssetClass.BOND_FUTURES,
        data_shape=DataShape.OHLCV,
    )


def instrument(symbol, instrument_id):
    return {
        "symbol": symbol,
        "id": instrument_id,
        "lseg_ric": symbol,
        "asset_class": AssetClass.BOND_FUTURES.value,
        "data_shape": DataShape.OHLCV.value,
    }


def test_existing_universe_uses_one_select_and_keeps_order():
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = [instrument(f"S{i}", i) for i in reversed(range(200))]
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    assert job._ensure_instruments(conn, [spec(f"S{i}") for i in range(200)]) == list(
        range(200)
    )
    cur.execute.assert_called_once()
    assert "symbol = ANY(%s)" in cur.execute.call_args.args[0]
    assert len(cur.execute.call_args.args[1][0]) == 200
    assert cur.execute.call_args.args[0].strip().startswith("SELECT")


def test_missing_duplicate_symbol_registered_only_once():
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.side_effect = [[instrument("OLD", 1)], [instrument("NEW", 2)]]
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    assert job._ensure_instruments(conn, [spec("NEW"), spec("OLD"), spec("NEW")]) == [
        2,
        1,
        2,
    ]
    lookup, insert = cur.execute.call_args_list
    assert lookup.args[1] == [["NEW", "OLD"]]
    assert "ON CONFLICT (symbol) DO NOTHING" in insert.args[0]
    assert insert.args[1][0] == ["NEW"]


@pytest.mark.parametrize("field", ["lseg_ric", "asset_class", "data_shape"])
@pytest.mark.parametrize("race", [False, True])
def test_registration_rejects_conflicts_including_concurrent_insert(field, race):
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    row = instrument("OLD", 1)
    row[field] = "wrong"
    cur.fetchall.side_effect = [[], [], [row]] if race else [[row]]
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    with pytest.raises(ValueError, match=f"OLD.*{field}.*wrong"):
        job._ensure_instruments(conn, [spec("OLD")])
    assert cur.execute.call_count == (3 if race else 1)


def test_concurrent_registration_reuses_winning_id():
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.side_effect = [[], [instrument("B", 2)], [instrument("A", 1)]]
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    assert job._ensure_instruments(conn, [spec("B"), spec("A")]) == [2, 1]
    assert cur.execute.call_args.args[1] == [["A"]]


def test_empty_universe_issues_no_queries():
    conn = MagicMock()
    job = ExtractionJob(1, MagicMock(), SchedulerConfig())
    assert job._ensure_instruments(conn, []) == []
    conn.cursor.assert_not_called()


@pytest.mark.parametrize("sdk_crash", [False, True])
def test_daily_job_batches_state_coverage_and_history(monkeypatch, sdk_crash):
    from contextlib import contextmanager
    from datetime import date

    import pandas as pd

    from lseg_toolkit.exceptions import DataRetrievalError
    from lseg_toolkit.timeseries.scheduler import jobs, models

    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = []
    active = False

    @contextmanager
    def transaction():
        nonlocal active
        assert not active
        active = True
        try:
            yield
        finally:
            active = False

    conn.transaction = transaction
    client = MagicMock()
    job = ExtractionJob(1, client, SchedulerConfig())
    specs = [
        InstrumentSpec(f"FX{i}", f"FX{i}=", AssetClass.FX_SPOT, DataShape.QUOTE)
        for i in range(20)
    ]
    ids = list(range(1, 21))
    rics = [item.ric for item in specs]
    monkeypatch.setattr(models, "build_universe", lambda group: specs)
    monkeypatch.setattr(job, "_ensure_instruments", lambda *_a: ids)
    row = {
        "name": "daily",
        "instrument_group": "fx_spot",
        "enabled": True,
        "schedule_cron": "0 18 * * mon-fri",
        "granularity": "daily",
        "lookback_days": 5,
    }
    monkeypatch.setattr(jobs, "get_job_by_id", lambda *_a: row)
    monkeypatch.setattr(jobs, "create_run", lambda *_a: 42)
    monkeypatch.setattr(jobs, "complete_run", MagicMock())
    saved = {}
    states = {}

    def history(*, rics, start, end, interval, raise_on_none, fields=None):
        assert not active
        assert fields is None and raise_on_none and interval == "daily"
        if isinstance(rics, list):
            if sdk_crash:
                raise TypeError("'UniverseContainer' object is not subscriptable")
            return pd.DataFrame(
                {(ric, "BID"): [i + 1] for i, ric in enumerate(rics)}, index=[end]
            )
        if rics == "FX4=":
            raise DataRetrievalError("bad instrument")
        return pd.DataFrame({"BID": [1]}, index=[end])

    def save(_conn, ident, frame, *_args, **_kwargs):
        assert active
        return len(frame)

    def coverage(_conn, ident, _interval, first, last):
        assert active
        saved[ident] = [(first, last)]

    def state(_conn, _job, ident, *, success, **kwargs):
        assert active == success
        assert ("last_date" in kwargs) == success
        states[ident] = success

    client.get_history.side_effect = history
    monkeypatch.setattr(jobs, "save_timeseries", save)
    monkeypatch.setattr(jobs, "save_fetch_coverage", coverage)
    monkeypatch.setattr(
        jobs, "load_fetch_coverage", lambda _c, ident, *_a: saved[ident]
    )
    monkeypatch.setattr(jobs, "upsert_instrument_state", state)
    result = job.execute(conn)
    reads = [
        c for c in cur.execute.call_args_list if "FROM scheduler_state" in c.args[0]
    ]
    assert len(reads) == 1
    assert "instrument_id = ANY(%s)" in reads[0].args[0]
    assert reads[0].args[1] == [1, ids]
    assert (
        sum("FROM fetch_coverage" in c.args[0] for c in cur.execute.call_args_list) == 1
    )
    calls = client.get_history.call_args_list
    assert calls[0].kwargs["rics"] == rics
    assert [c.kwargs["rics"] for c in calls[1:]] == (rics if sdk_crash else [])
    assert (
        result.instruments_success
        == result.rows_extracted
        == len(saved)
        == 20 - int(sdk_crash)
    )
    assert result.instruments_failed == int(sdk_crash)
    assert states == {ident: not (sdk_crash and ident == 5) for ident in ids}
    assert all(isinstance(bounds[0][0], date) for bounds in saved.values())
    if sdk_crash:
        assert result.errors == ["FX4: bad instrument"]
        assert 5 not in saved
