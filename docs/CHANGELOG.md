# Changelog

All notable changes to this project are documented here.

## [Unreleased]

### Added
- Timeseries extraction/storage groundwork for futures, FX, OIS, FRAs, sovereign yields, and STIR products
- Scheduler CLI + daemon support for recurring extraction jobs
- Fed Funds continuous extraction, roll-handling helpers, and smoke-test coverage
- FOMC meeting / rate-decision sync and storage support
- Prediction-markets subsystem for Kalshi, Polymarket, and FedWatch comparison workflows
- Bond-basis helpers and additional timeseries storage utilities
- `make ci-local` and `make install-hooks` for reliable local contributor workflow

### Changed
- `lseg-extract` requests only dates that are not stored yet; `--refresh` requests everything
- Intraday bars are requested directly and several pages at a time, about 6 times faster
- Daily and longer scheduler backfills use one request instead of 90-day chunks
- A provider outage no longer costs one retry cycle per instrument; failed requests wait
  `SCHEDULER_REQUEST_RETRY_DELAY` (5 seconds) instead of the job's 60 second retry delay
- Valuation and return ratios for an index load about 4 times faster
- Earnings-date prices for several dates share a request, about 4 times faster for an index
- Repeated FOMC syncs make 3 requests instead of 31: archive years already stored are skipped
- Treasury auctions load in one request instead of five
- Kalshi candles are requested for up to 100 markets at a time, and last trades only for markets
  whose volume changed
- The Polymarket daily refresh covers the Fed tag by default (`all_markets=True` for every open
  market) and no longer takes `limit`
- Polymarket candles resume at the newest stored bar, and a day is stored once it is over
- Documentation now reflects timeseries, scheduler, FOMC, and prediction-markets as first-class repo surfaces
- CI-aligned contributor guidance now centers on `make ci-local`
- Repo examples/docs now avoid stale flags and outdated schema/table names

### Fixed
- `lseg-screener` works again with a country filter, including the default `--country US`
- `lseg-earnings` no longer misses most releases of a large index: LSEG shortens long event
  lists without notice, so only earnings releases are requested now
- Commands using the database exit immediately instead of after about 20 seconds
- Long intraday requests no longer lose their oldest bars to an SDK paging bug
- Treasury futures no longer fail on holidays or on a single bar LSEG does not have
- Bars fetched before the session closed are refreshed once it has
- Fixings published after the run that first asked for them are now stored
- Repeatedly failing instruments are retried daily instead of being paused forever
- FOMC decisions use the rate effective the day after the statement
- ECB and Bank of Canada decisions are dated by their announcement, not by the day the rate
  changed, and the ECB, Bank of Canada and Bank of England tables include holds. The next sync
  removes the rows with the old dates, except those with votes or links added
- The Bank of Canada meeting schedule loads again; the site refuses browser user agents
- A failed FOMC sync no longer stops the Kalshi refresh when meetings are already stored
- Kalshi backfills include markets that Kalshi moved to its archive, and the daily refresh can
  still settle them
- Polymarket trades load again, from the endpoint that replaced the retired one
- Polymarket listings no longer rely on filters the API ignores; closed markets can be listed
- Polymarket markets get their `result`, and stored markets are updated after they close
- One failing prediction market no longer stops the refresh or candle backfill of the others
- Bond-basis histories include the start date, all of the last day of intraday bars, and SOFR
- `pytest` no longer runs live tests by default, and none of them write to a configured database
- Removed stale CLI/documentation references such as nonexistent `--db` / `--ric` examples
- Archived implementation-plan / roadmap docs that had become historical rather than active guidance
- Reconciled bond-futures mapping docs with current code in `timeseries/constants.py`

### Removed
- `DataCache` async methods; `get_or_fetch_many` already groups the requests of several RICs
- Ignored settings: `SCHEDULER_LOOKBACK_DAYS`, `SCHEDULER_MAX_CHUNK_DAYS`, the scheduler's
  `priority_*` fields, `DatabaseConfig.batch_size`, and the `db_path` arguments left from DuckDB
- Unused helpers: `FuturesMonth`, `InstrumentGroup`, `CacheError`, `get_roll_calendar`,
  `get_futures_month_code`, `fetch.get_continuous_ric`, `get_instrument_by_ric`,
  `get_instrument_state`, `get_extraction_progress`, `extract_contract_life_from_strip`,
  `convert_datetime_to_timezone`, `convert_earnings_times`, `get_mkt_cap_range`,
  `get_fomc_meeting_by_date`, `get_next_fomc_meeting` and `get_meeting_date_range`
- `PolymarketClient.list_simplified_markets` and `list_tags`, the `active` and `archived` listing
  filters, and `link_fomc_meeting` from the Kalshi extractor
- `ExtractionResult.parquet_path` in the extraction pipeline; use the run's `parquet_files`
- New databases no longer get the unused `extraction_progress` table and `data_coverage` view;
  existing databases keep theirs
- The Mermaid rendering script and its pre-commit hook; the docs contain no diagrams

## [0.1.0] - 2025-10-29

### Completed Features

#### Earnings Report Generator
- Screen index constituents by upcoming earnings dates
- 13 global indices supported
- Market-cap filtering
- Timezone conversion for earnings times
- Excel export with detailed formatting
- Snapshot-date system for point-in-time consistency

#### Equity Screener
- Equity screening with valuation and return metrics
- Historical snapshot support
- Excel export with sector breakdown

#### Infrastructure
- Modular LSEG client
- Shared processing / Excel export utilities
- WSL2 and local connectivity documentation
