"""
Time series extraction pipeline.

Orchestrates fetching, processing, and storage of time series data.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg

from lseg_toolkit.timeseries._contracts import futures_root
from lseg_toolkit.timeseries._registry import get_registry
from lseg_toolkit.timeseries.cache import DateGap, detect_gaps, overlapping_gaps
from lseg_toolkit.timeseries.calendars import (
    _schedule,
    treasury_sessions_in_range,
    unexplained_sessions,
)
from lseg_toolkit.timeseries.client import get_client
from lseg_toolkit.timeseries.config import TimeSeriesConfig
from lseg_toolkit.timeseries.constants import (
    EUROPEAN_FUTURES_MAPPING,
    STIR_CME_TO_LSEG,
    TREASURY_FUTURES_MAPPING,
    get_fra_ric,
    get_ois_ric,
)
from lseg_toolkit.timeseries.enums import AssetClass, DataShape, Granularity, RollMethod
from lseg_toolkit.timeseries.export import export_to_parquet
from lseg_toolkit.timeseries.fed_funds.extraction import (
    get_ff_continuous_symbol,
    get_ff_display_name,
    parse_ff_continuous_rank,
)
from lseg_toolkit.timeseries.fetch import (
    GOVT_YIELD_SYMBOL_PATTERN,
    fetch_futures,
    fetch_grouped_history,
    fetch_single_history,
    get_bond_contract_chain,
    parse_govt_yield_symbol,
    resolve_ric,
)
from lseg_toolkit.timeseries.models import RollEvent
from lseg_toolkit.timeseries.rolling import build_continuous
from lseg_toolkit.timeseries.storage import (
    get_connection,
    get_data_shape,
    get_instrument,
    load_timestamps,
    log_extraction,
    save_instrument,
    save_roll_events,
    save_timeseries,
)
from lseg_toolkit.timeseries.storage.fetch_coverage import (
    load_fetch_coverage,
    save_fetch_coverage,
    settled_through,
)
from lseg_toolkit.timeseries.storage.field_mapping import FieldMapper

logger = logging.getLogger(__name__)


@contextmanager
def timer(description: str, verbose: bool = True):
    """Context manager to time code blocks."""
    start = time.time()
    yield
    elapsed = time.time() - start
    if verbose:
        print(f"  {description}: {elapsed:.2f}s")


@dataclass
class ExtractionResult:
    """Result of a time series extraction."""

    symbol: str
    rows_fetched: int
    start_date: date | None
    end_date: date | None
    success: bool
    error: str | None = None
    roll_events: int = 0
    parquet_path: Path | None = None
    up_to_date: bool = False  # Every requested date was already stored


@dataclass
class _Target:
    """One vendor series to extract, and the ranges still to be requested."""

    symbol: str
    ric: str
    asset_class: AssetClass
    details: dict[str, Any] = field(default_factory=dict)
    expected: pd.DatetimeIndex | None = None
    gaps: list[DateGap] = field(default_factory=list)
    fetched: list[tuple[DateGap, pd.DataFrame]] = field(default_factory=list)
    error: Exception | None = None


def _failure(symbol: str, error: str) -> ExtractionResult:
    return ExtractionResult(symbol, 0, None, None, False, error=error)


@dataclass
class PipelineResult:
    """Result of the full pipeline run."""

    config: TimeSeriesConfig
    results: list[ExtractionResult] = field(default_factory=list)
    total_rows: int = 0
    elapsed_seconds: float = 0.0
    parquet_files: list[Path] = field(default_factory=list)

    @property
    def success_count(self) -> int:
        """Number of successful extractions."""
        return sum(1 for r in self.results if r.success)

    @property
    def failure_count(self) -> int:
        """Number of failed extractions."""
        return sum(1 for r in self.results if not r.success)


class TimeSeriesExtractionPipeline:
    """
    Pipeline for extracting time series data from LSEG.

    Orchestrates the full workflow:
    1. Resolve symbols to LSEG RICs
    2. Fetch the dates that are not stored yet (all of them with ``refresh``)
    3. Build continuous contracts (optional)
    4. Store to TimescaleDB
    5. Export to Parquet (optional)
    """

    def __init__(self, config: TimeSeriesConfig, verbose: bool = True):
        """
        Initialize extraction pipeline.

        Args:
            config: Extraction configuration.
            verbose: Print progress messages.
        """
        self.config = config
        self.verbose = verbose
        self._closed_sessions: pd.DatetimeIndex | None = None

    def run(self) -> PipelineResult:
        """
        Execute the full extraction pipeline.

        Returns:
            PipelineResult with extraction details.
        """
        self._closed_sessions = None
        start_time = time.time()
        result = PipelineResult(config=self.config)

        if self.verbose:
            self._print_config()

        try:
            # Determine asset class (auto-detect if not specified)
            asset_class = self.config.asset_class
            if asset_class is None:
                asset_class = self._detect_asset_class(self.config.symbols)

            extractors = {
                AssetClass.BOND_FUTURES: self._extract_futures,
                AssetClass.INDEX_FUTURES: self._extract_futures,
                AssetClass.FX_FUTURES: self._extract_futures,
                AssetClass.COMMODITY_FUTURES: self._extract_futures,
                AssetClass.FX_SPOT: self._extract_fx,
                AssetClass.STIR_FUTURES: self._extract_stir_futures,
                AssetClass.OIS: self._extract_ois,
                AssetClass.GOVT_YIELD: self._extract_treasury_yields,
                AssetClass.FRA: self._extract_fras,
            }
            result.results = extractors.get(asset_class, self._extract_generic)()
            result.total_rows = sum(r.rows_fetched for r in result.results)

            if self.config.export_parquet:
                for extraction in result.results:
                    if not extraction.success:
                        continue
                    try:
                        files = export_to_parquet(
                            output_dir=self.config.parquet_dir,
                            symbol=extraction.symbol,
                            granularity=self.config.granularity,
                            # Export the stored history, not just this fetch window:
                            # replacing a yearly partition must not truncate older rows.
                        )
                        if not files:
                            raise RuntimeError("No Parquet files produced")
                        result.parquet_files.extend(files)
                        if len(files) == 1:
                            extraction.parquet_path = files[0]
                    except Exception as exc:
                        extraction.success = False
                        extraction.error = (
                            f"Data stored, but Parquet export failed: {exc}"
                        )

        finally:
            get_client().close()

        result.elapsed_seconds = time.time() - start_time

        if self.verbose:
            self._print_summary(result)

        return result

    def _detect_asset_class(self, symbols: list[str]) -> AssetClass:
        """Auto-detect asset class from symbols."""
        if not symbols:
            return AssetClass.BOND_FUTURES

        sample = symbols[0].upper().removesuffix("=")

        # Check for OIS pattern
        if "OIS" in sample:
            return AssetClass.OIS

        # Check for FX pattern (6 letters like EURUSD)
        if len(sample) == 6 and sample.isalpha():
            return AssetClass.FX_SPOT

        if parse_ff_continuous_rank(sample) is not None or sample.startswith(
            ("FF_CONTINUOUS", "FFC")
        ):
            return AssetClass.STIR_FUTURES

        # Check for FRA pattern (contains X)
        if "X" in sample and sample.endswith("F"):
            return AssetClass.FRA

        # Check for Treasury yield pattern
        if GOVT_YIELD_SYMBOL_PATTERN.fullmatch(sample):
            return AssetClass.GOVT_YIELD

        # Default to futures
        return AssetClass.BOND_FUTURES

    def _extract_stir_futures(self) -> list[ExtractionResult]:
        """Extract STIR futures. Currently supports Fed Funds continuous ranks."""
        supported = self.config.granularity in (Granularity.DAILY, Granularity.HOURLY)
        items: list[_Target | ExtractionResult] = []
        for symbol in self.config.symbols:
            rank = parse_ff_continuous_rank(symbol)
            if rank is None:
                items.append(_failure(symbol, "Unsupported STIR symbol or rank"))
                continue
            canonical = get_ff_continuous_symbol(rank)
            if not supported:
                items.append(
                    _failure(
                        canonical, "Fed Funds supports only daily/hourly extraction"
                    )
                )
                continue
            details = {
                "name": get_ff_display_name(rank),
                "underlying": "FF",
                "exchange": "CME",
                "continuous_type": "continuous",
            }
            items.append(
                _Target(canonical, f"FFc{rank}", AssetClass.STIR_FUTURES, details)
            )
        return self._extract_targets(items)

    def _extract_futures(self) -> list[ExtractionResult]:
        """Extract futures data."""
        results: list[ExtractionResult] = []

        if self.config.continuous:
            for symbol in self.config.symbols:
                try:
                    if self.config.roll_method != RollMethod.VOLUME_SWITCH:
                        raise ValueError(
                            "Pipeline continuous extraction supports volume_switch only; "
                            "expiry/first-notice/fixed-day rolling requires verified "
                            "exchange expiry metadata, not the end of a fetch window."
                        )
                    if self.config.granularity != Granularity.DAILY:
                        raise ValueError("Custom volume rolling requires daily data")
                    contracts = get_bond_contract_chain(
                        symbol, self.config.start_date, self.config.end_date
                    )
                    data = fetch_futures(
                        contracts,
                        self.config.start_date,
                        self.config.end_date,
                        self.config.granularity,
                        continuous=False,
                    )
                    # The extra following quarter is optional; every contract
                    # covering the requested window must be present.
                    required = contracts[:-1] if len(contracts) > 1 else contracts
                    missing = [
                        ric for ric in required if ric not in data or data[ric].empty
                    ]
                    if missing:
                        raise ValueError(
                            "Incomplete contract chain; missing: " + ", ".join(missing)
                        )
                    result = self._build_and_store_continuous(symbol, data)
                except Exception as exc:
                    result = _failure(symbol, str(exc))
                results.append(result)
        else:
            registry = get_registry()
            targets = []
            for symbol in self.config.symbols:
                # Resolve aliases outside the exchange map through the registry.
                known = symbol == "HSI_FUT" or symbol in STIR_CME_TO_LSEG
                request = registry.provider_ric(symbol) if known else symbol
                ric = resolve_ric(request, AssetClass.BOND_FUTURES)
                asset = registry.get_asset_class(f"{futures_root(ric)}c1")
                targets.append(
                    _Target(
                        "HSI_FUT" if symbol == "HSI" else symbol,
                        ric,
                        asset or AssetClass.BOND_FUTURES,
                    )
                )
            results = self._extract_targets(targets)

        return results

    def _build_and_store_continuous(
        self, symbol: str, data: dict[str, pd.DataFrame]
    ) -> ExtractionResult:
        """Build continuous contract and store."""
        try:
            with timer(f"Building continuous {symbol}", self.verbose):
                continuous_df, roll_events = build_continuous(
                    data,
                    roll_method=self.config.roll_method,
                    continuous_type=self.config.continuous_type,
                    roll_days_before=self.config.roll_days_before,
                )

            writable = FieldMapper.writable_frame(continuous_df, DataShape.OHLCV)
            if writable.empty or len(writable) != len(continuous_df):
                raise ValueError(
                    "Continuous history contains missing prices or duplicate timestamps"
                )
            # A nonempty chain alone does not prove the stitched output covers
            # its observations. Missing crossovers can silently truncate a tail.
            observed_dates = {
                day
                for df in data.values()
                for day in pd.to_datetime(df.index).date
                if self.config.start_date <= day <= self.config.end_date
            }
            output_dates = set(pd.DatetimeIndex(writable.index).date)
            if observed_dates - output_dates:
                raise ValueError(
                    "Continuous history drops observed dates; incomplete roll coverage"
                )

            ric = resolve_ric(symbol, AssetClass.BOND_FUTURES)
            underlying = futures_root(ric)
            if underlying in TREASURY_FUTURES_MAPPING.values():
                exchange = "CME"
                if self._closed_sessions is None:
                    sessions = treasury_sessions_in_range(
                        self.config.start_date, self.config.end_date
                    )
                    today = datetime.now(UTC).date()
                    self._closed_sessions = sessions[sessions.date < today]
                if len(
                    unexplained_sessions(
                        self._closed_sessions, pd.to_datetime(sorted(output_dates))
                    )
                ):
                    raise ValueError(
                        "Continuous history is missing closed CME sessions"
                    )
            elif underlying in EUROPEAN_FUTURES_MAPPING.values():
                exchange = "ICE" if underlying == "FLG" else "EUREX"
            elif underlying == "JGB":
                exchange = "OSE"
            else:
                raise ValueError(f"Unknown bond futures exchange for {underlying}")

            # Storage keys by symbol. Isolate custom series from vendor history
            # and from each other, including aliases such as ZN and TYc1.
            method = self.config.roll_method.value.upper()
            adjustment = self.config.continuous_type.value
            # Derived series have no vendor RIC. Use the same synthetic key
            # for both lookup columns so resolving TYc1 cannot return a custom series.
            base = underlying if ric == f"{underlying}c1" else ric
            series = f"{base}_{method}_{adjustment.upper()}"
            return self._store_timeseries(
                symbol=series,
                df=writable,
                asset_class=AssetClass.BOND_FUTURES,
                ric=series,
                underlying=underlying,
                exchange=exchange,
                continuous_type=adjustment,
                roll_events=roll_events,
            )
        except Exception as exc:
            logger.error("Failed to build continuous for %s: %s", symbol, exc)
            return _failure(symbol, str(exc))

    def _extract_fx(self) -> list[ExtractionResult]:
        """Extract FX data."""
        return self._extract_targets(
            [
                _Target(
                    pair,
                    resolve_ric(pair, AssetClass.FX_SPOT),
                    AssetClass.FX_SPOT,
                    {"base_currency": pair[:3], "quote_currency": pair[3:6]},
                )
                for pair in self.config.symbols
            ]
        )

    def _extract_ois(self) -> list[ExtractionResult]:
        return self._extract_usd_rates(AssetClass.OIS)

    def _extract_fras(self) -> list[ExtractionResult]:
        return self._extract_usd_rates(AssetClass.FRA)

    def _extract_usd_rates(self, asset_class: AssetClass) -> list[ExtractionResult]:
        if self.config.granularity != Granularity.DAILY:
            return self._daily_only_failures()
        is_ois = asset_class == AssetClass.OIS
        suffix = "OIS" if is_ois else "F"
        get_ric = get_ois_ric if is_ois else get_fra_ric
        targets = []
        for symbol in self.config.symbols:
            tenor = symbol.upper().removesuffix("=").removeprefix("USD")
            tenor = tenor.removesuffix(suffix)
            ric = get_ric("USD", tenor)
            details = {
                "currency": "USD",
                "tenor": tenor,
                "reference_rate": "SOFR" if is_ois else None,
            }
            targets.append(_Target(ric.removesuffix("="), ric, asset_class, details))
        return self._extract_targets(targets)

    def _daily_only_failures(self) -> list[ExtractionResult]:
        return [
            _failure(symbol, "Only daily data is supported for this asset class")
            for symbol in self.config.symbols
        ]

    def _extract_treasury_yields(self) -> list[ExtractionResult]:
        """Extract government yield curves, defaulting bare tenors to US Treasuries."""
        if self.config.granularity != Granularity.DAILY:
            return self._daily_only_failures()
        targets = []
        for configured_symbol in self.config.symbols:
            country, tenor, symbol, ric = parse_govt_yield_symbol(configured_symbol)
            details = {"country": country, "tenor": tenor}
            targets.append(_Target(symbol, ric, AssetClass.GOVT_YIELD, details))
        return self._extract_targets(targets)

    def _extract_generic(self) -> list[ExtractionResult]:
        return [
            _failure(symbol, f"Unsupported asset class: {self.config.asset_class}")
            for symbol in self.config.symbols
        ]

    def _extract_targets(
        self, items: Sequence[_Target | ExtractionResult]
    ) -> list[ExtractionResult]:
        """Request and store what is missing, passing results through in order."""
        targets = [item for item in items if isinstance(item, _Target)]
        try:
            self._plan(targets)
        except Exception as exc:
            # Without the database there is nowhere to put the data.
            logger.error("Failed to read stored coverage: %s", exc)
            return [
                _failure(item.symbol, str(exc)) if isinstance(item, _Target) else item
                for item in items
            ]
        with timer("Fetching data", self.verbose and any(t.gaps for t in targets)):
            self._fetch(targets)
        return [
            self._store_target(item) if isinstance(item, _Target) else item
            for item in items
        ]

    def _plan(self, targets: list[_Target]) -> None:
        """Leave out dates that a settled request has already covered."""
        config = self.config
        window = config.start_date, config.end_date
        for target in targets:
            target.expected = _schedule(
                target.symbol, *window, config.granularity, None
            )
            target.gaps = [DateGap(*window)]
        if config.refresh or not targets:
            return
        with get_connection() as conn:
            for target in targets:
                instrument = get_instrument(conn, target.symbol)
                if instrument is None:
                    continue
                target.gaps = detect_gaps(
                    conn,
                    target.symbol,
                    *window,
                    config.granularity,
                    expected_timestamps=target.expected,
                    covered_ranges=load_fetch_coverage(
                        conn, instrument["id"], config.granularity, *window
                    ),
                )

    def _fetch(self, targets: list[_Target]) -> None:
        requests = [
            (target, target.ric, gap.start, gap.end)
            for target in targets
            for gap in target.gaps
        ]
        if not requests:
            return
        client = get_client()

        def fetch_one(
            target: _Target, first: date, last: date, interval: Granularity
        ) -> pd.DataFrame:
            return fetch_single_history(client, target.ric, first, last, interval)

        for target, first, last, raw in fetch_grouped_history(
            client,
            requests,
            self.config.granularity,
            pending=lambda target: target.error is None,
            fetch_one=fetch_one,
        ):
            try:
                if isinstance(raw, Exception):
                    raise raw
                shape = get_data_shape(target.asset_class)
                frame = FieldMapper.provider_frame(raw, shape, target.ric)
                target.fetched.append((DateGap(first, last), frame))
            except Exception as exc:
                logger.warning("Failed to fetch %s: %s", target.symbol, exc)
                target.error = exc

    def _store_target(self, target: _Target) -> ExtractionResult:
        if target.error is not None:
            return _failure(target.symbol, str(target.error))
        if not target.gaps:
            return ExtractionResult(target.symbol, 0, None, None, True, up_to_date=True)
        frames = [frame for _, frame in target.fetched if not frame.empty]
        return self._store_timeseries(
            symbol=target.symbol,
            df=pd.concat(frames) if frames else pd.DataFrame(),
            asset_class=target.asset_class,
            ric=target.ric,
            target=target,
            **target.details,
        )

    def _save_coverage(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        instrument_id: int,
        target: _Target,
    ) -> None:
        """Mark the fetched ranges as stored, unless known sessions are missing."""
        window = self.config.start_date, self.config.end_date
        granularity = self.config.granularity
        if target.expected is not None:
            stored = load_timestamps(
                conn,
                target.symbol,
                *window,
                granularity,
                data_shape=get_data_shape(target.asset_class),
                instrument_id=instrument_id,
            )
            missing = detect_gaps(
                conn,
                target.symbol,
                *window,
                granularity,
                expected_timestamps=target.expected,
                cached_data=pd.DataFrame(index=stored),
                refresh_mutable=False,
            )
            if missing := overlapping_gaps(missing, target.gaps):
                logger.warning(
                    "%s has no data for %s sessions between %s and %s; "
                    "the next run will request them again",
                    target.symbol,
                    len(missing),
                    missing[0].start,
                    missing[-1].end,
                )
                return
        for gap, frame in target.fetched:
            settled = settled_through(
                gap.start, gap.end, pd.to_datetime(frame.index, utc=True)
            )
            save_fetch_coverage(conn, instrument_id, granularity, gap.start, settled)

    def _store_timeseries(
        self,
        symbol: str,
        df: pd.DataFrame,
        asset_class: AssetClass,
        ric: str,
        roll_events: list[RollEvent] | None = None,
        target: _Target | None = None,
        **kwargs,
    ) -> ExtractionResult:
        """Store observations and, for a vendor series, the ranges they cover."""
        first, last = self.config.start_date, self.config.end_date
        if target is not None:
            first, last = target.gaps[0].start, target.gaps[-1].end
        if df.empty and (
            target is None
            or (first, last) == (self.config.start_date, self.config.end_date)
        ):
            return _failure(symbol, "No data returned")

        try:
            with get_connection() as conn:
                instrument_name = kwargs.pop("name", symbol)
                # Save instrument
                inst_id = save_instrument(
                    conn,
                    symbol=symbol,
                    name=instrument_name,
                    asset_class=asset_class,
                    lseg_ric=ric,
                    **kwargs,
                )

                rows = 0
                if not df.empty:
                    rows = save_timeseries(
                        conn,
                        inst_id,
                        df,
                        self.config.granularity,
                        data_shape=get_data_shape(asset_class),
                    )
                if rows != len(df):
                    raise ValueError(
                        f"Incomplete save for {symbol}: wrote {rows} of {len(df)} rows"
                    )
                if roll_events and save_roll_events(conn, symbol, roll_events) != len(
                    roll_events
                ):
                    raise ValueError(f"Incomplete roll event save for {symbol}")
                if target is not None:
                    self._save_coverage(conn, inst_id, target)

                # Log extraction
                log_extraction(conn, symbol, first, last, self.config.granularity, rows)

            return ExtractionResult(
                symbol=symbol,
                rows_fetched=rows,
                start_date=df.index.min().date() if rows else None,
                end_date=df.index.max().date() if rows else None,
                success=True,
                roll_events=len(roll_events or []),
            )

        except Exception as e:
            logger.error(f"Failed to store {symbol}: {e}")
            return _failure(symbol, str(e))

    def _print_config(self) -> None:
        """Print extraction configuration."""
        print("=" * 80)
        print("TIME SERIES EXTRACTION")
        print("=" * 80)
        print(f"Symbols:      {', '.join(self.config.symbols)}")
        print(
            f"Asset Class:  {self.config.asset_class.value if self.config.asset_class else 'auto'}"
        )
        print(f"Date Range:   {self.config.start_date} to {self.config.end_date}")
        print(f"Granularity:  {self.config.granularity.value}")
        if self.config.continuous:
            print(f"Continuous:   {self.config.continuous_type.value}")
            print(f"Roll Method:  {self.config.roll_method.value}")
        print("Database:     PostgreSQL (via TSDB_* env vars)")
        if self.config.export_parquet:
            print(f"Parquet Dir:  {self.config.parquet_dir}")
        print("=" * 80)
        print()

    def _print_summary(self, result: PipelineResult) -> None:
        """Print extraction summary."""
        print()
        print("=" * 80)
        print("EXTRACTION SUMMARY")
        print("=" * 80)
        print(f"Total Rows:   {result.total_rows:,}")
        print(f"Successful:   {result.success_count}/{len(result.results)}")
        if current := sum(r.up_to_date for r in result.results):
            print(f"Up to date:   {current} (use --refresh to request them again)")
        print(f"Elapsed:      {result.elapsed_seconds:.2f}s")
        if result.parquet_files:
            print(f"Parquet:      {len(result.parquet_files)} files")

        if result.failure_count > 0:
            print("\nFailed extractions:")
            for r in result.results:
                if not r.success:
                    print(f"  {r.symbol}: {r.error}")

        print("=" * 80)
