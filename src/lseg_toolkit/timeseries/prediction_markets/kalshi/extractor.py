"""Kalshi data extraction orchestrator.

Handles historical backfill and daily refresh of prediction market data.
Follows FK dependency order: platform → series → markets → candlesticks.
"""

import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from typing import Any

import httpx
import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries.fomc import sync_fomc_meetings
from lseg_toolkit.timeseries.fomc.storage import get_fomc_meetings
from lseg_toolkit.timeseries.prediction_markets.kalshi.client import (
    FIRST_MARKET_TS,
    KalshiClient,
)
from lseg_toolkit.timeseries.prediction_markets.models import (
    Candlestick,
    Market,
    Series,
)
from lseg_toolkit.timeseries.prediction_markets.schema import seed_kalshi_platform
from lseg_toolkit.timeseries.prediction_markets.storage import (
    upsert_candlesticks,
    upsert_market,
    upsert_markets,
    upsert_series,
)
from lseg_toolkit.timeseries.storage import get_connection

from .._normalize import fomc_meeting_ids, parse_timestamp, parse_utc_timestamp

logger = logging.getLogger(__name__)

SERIES_TICKERS = ["KXFED", "KXFEDDECISION", "KXRATECUTCOUNT"]

# Limits of one batch candle request
MAX_BATCH_TICKERS = 100
MAX_BATCH_CANDLES = 10_000
DAY_SECONDS = 86_400

# Regex to extract strike value from tickers like KXFED-26JAN-T4.50
_STRIKE_RE = re.compile(r"-T(\d+\.?\d*)$")


type Connection = psycopg.Connection[dict[str, Any]]
type ConnectionFactory = Callable[[], AbstractContextManager[Connection]]


def _field(raw: dict, name: str, suffix: str) -> Any:
    value = raw.get(f"{name}_{suffix}")
    return value if value is not None and value != "" else raw.get(name)


def parse_market(
    raw: dict,
    platform_id: int,
    series_id: int | None = None,
) -> Market:
    """Parse a Kalshi API market dict into a Market model."""
    ticker = raw.get("ticker", "")

    # Extract strike value from ticker (e.g., T4.50)
    strike_match = _STRIKE_RE.search(ticker)
    strike_value = float(strike_match.group(1)) if strike_match else None

    # Kalshi API v2 uses _dollars/_fp suffixes; fall back to legacy names
    last_price = _field(raw, "last_price", "dollars")
    volume = _field(raw, "volume", "fp")
    open_interest = _field(raw, "open_interest", "fp")

    # Normalize status: API currently uses "open" / "settled".
    # Older docs/examples referenced "active" / "finalized".
    status = raw.get("status")
    if status == "open":
        status = "active"
    elif status == "finalized":
        status = "settled"

    return Market(
        platform_id=platform_id,
        series_id=series_id,
        market_ticker=ticker,
        platform_market_id=ticker,
        event_ticker=raw.get("event_ticker"),
        title=raw.get("title", ""),
        subtitle=raw.get("subtitle"),
        strike_value=strike_value,
        open_time=parse_timestamp(raw.get("open_time")),
        close_time=parse_timestamp(raw.get("close_time")),
        **({"status": status} if status else {}),
        result=raw.get("result") or None,
        settlement_value=_get_price(raw, "settlement_value"),
        last_price=float(last_price) if last_price is not None else None,
        last_trade_time=parse_timestamp(raw.get("last_trade_time")),
        volume=int(float(volume)) if volume is not None else None,
        open_interest=int(float(open_interest)) if open_interest is not None else None,
    )


def _get_price(d: dict, key: str) -> float | None:
    """Extract a price value, handling both v1 and v2 API field names."""
    # v2 uses _dollars suffix, v1 uses plain names
    val = _field(d, key, "dollars")
    return float(val) if val is not None else None


def parse_candlestick(raw: dict, market_id: int) -> Candlestick:
    """Parse a Kalshi API candlestick dict into a Candlestick model."""
    ts = parse_utc_timestamp(raw["end_period_ts"])
    if ts is None:
        raise ValueError("Invalid candlestick end timestamp")
    price = raw.get("price", {})
    yes_bid = raw.get("yes_bid", {})
    yes_ask = raw.get("yes_ask", {})

    # v2 uses volume_fp/open_interest_fp (string), v1 uses volume/open_interest (int)
    volume_raw = _field(raw, "volume", "fp")
    oi_raw = _field(raw, "open_interest", "fp")

    return Candlestick(
        market_id=market_id,
        ts=ts,
        price_open=_get_price(price, "open"),
        price_high=_get_price(price, "high"),
        price_low=_get_price(price, "low"),
        price_close=_get_price(price, "close"),
        price_mean=_get_price(price, "mean"),
        yes_bid_close=_get_price(yes_bid, "close"),
        yes_ask_close=_get_price(yes_ask, "close"),
        volume=int(float(volume_raw)) if volume_raw is not None else None,
        open_interest=int(float(oi_raw)) if oi_raw is not None else None,
    )


def _writer(conn: Connection) -> AbstractContextManager[Connection]:
    """Open an independent transaction on the same database as the metadata."""
    dsn = conn.info.dsn
    # psycopg deliberately omits the password from ConnectionInfo.dsn.
    password = getattr(conn.info, "password", None)
    if isinstance(password, str) and password:
        dsn = make_conninfo(dsn, password=password)
    return get_connection(dsn=dsn)


def _latest_candles(conn: Connection, market_ids: list[int]) -> dict[int, datetime]:
    if not market_ids:
        return {}
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT market_id, MAX(ts) AS latest_ts FROM pm_candlesticks
            WHERE market_id = ANY(%s) GROUP BY market_id
            """,
            (market_ids,),
        )
        return {row["market_id"]: row["latest_ts"] for row in cur.fetchall()}


def _candle_batches(
    starts: dict[str, int], end: int
) -> Iterator[tuple[list[str], int]]:
    """Group tickers with similar start times within Kalshi's request limits."""
    tickers = sorted(starts, key=lambda ticker: starts[ticker])
    while tickers:
        start = starts[tickers[0]]
        periods = max(end - start, 0) // DAY_SECONDS + 1
        size = max(1, min(MAX_BATCH_TICKERS, MAX_BATCH_CANDLES // periods))
        yield tickers[:size], start
        tickers = tickers[size:]


def _fetch_batch(
    client: KalshiClient, tickers: list[str], start: int
) -> dict[str, list[dict]]:
    """Fetch a batch, isolating a ticker that makes Kalshi reject all of it."""
    try:
        return client.get_candlesticks_batch(tickers, start_ts=start)
    except Exception as exc:
        rejected = (
            isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 400
        )
        if rejected and len(tickers) > 1:
            middle = len(tickers) // 2
            return _fetch_batch(client, tickers[:middle], start) | _fetch_batch(
                client, tickers[middle:], start
            )
        logger.exception("Failed to fetch Kalshi candles for %s", ", ".join(tickers))
        return {}


def _fetch_candles(
    client: KalshiClient, starts: dict[str, int], archived: set[str]
) -> Iterator[tuple[str, list[dict] | None]]:
    """Yield each market's candles, or None if they could not be fetched."""
    live = {ticker: ts for ticker, ts in starts.items() if ticker not in archived}
    for tickers, start in _candle_batches(live, int(time.time())):
        found = _fetch_batch(client, tickers, start)
        for ticker in tickers:
            candles = found.get(ticker)
            if candles is not None:
                # The batch starts with its oldest market.
                candles = [c for c in candles if c["end_period_ts"] >= starts[ticker]]
            yield ticker, candles
    for ticker in starts.keys() & archived:
        try:
            yield (
                ticker,
                client.get_historical_candlesticks(ticker, start_ts=starts[ticker]),
            )
        except Exception:
            logger.exception("Failed to fetch archived Kalshi candles for %s", ticker)
            yield ticker, None


def _store_candles(
    conn: Connection, raw: list[dict], market_id: int, settlement: Market | None
) -> int:
    """Commit one market's candles together with its settlement, if any."""
    candles = [parse_candlestick(c, market_id) for c in raw]
    if settlement is not None:
        # The candle endpoint can lag settlement. A successful HTTP response
        # alone does not confirm coverage of the last trade.
        final_trade = settlement.last_trade_time
        if final_trade and not any(c.ts >= final_trade for c in candles):
            raise ValueError("Candle history does not cover the final trade")
        if not candles and (settlement.volume or 0) > 0:
            raise ValueError("No candles returned for a traded settlement")
    elif not candles:
        return 0
    with conn.transaction():
        count = upsert_candlesticks(conn, candles)
        if settlement is not None:
            # Leave the market on the next refresh's watch list if either the
            # fetch or the final candle transaction fails.
            upsert_market(conn, settlement)
    return count


def _sync_candles(
    conn: Connection,
    client: KalshiClient,
    starts: dict[str, int],
    market_ids: dict[str, int],
    *,
    archived: set[str],
    settlements: dict[str, Market],
    failures: list[str],
    connection_factory: ConnectionFactory | None,
) -> int:
    """Store candles from each market's start time on; return the row count."""
    if not starts:
        return 0
    total = 0
    with connection_factory() if connection_factory else _writer(conn) as write_conn:
        for ticker, raw in _fetch_candles(client, starts, archived):
            try:
                if raw is None:
                    raise ValueError("No candle history returned")
                total += _store_candles(
                    write_conn, raw, market_ids[ticker], settlements.get(ticker)
                )
            except Exception:
                logger.exception("Failed to refresh Kalshi candles for %s", ticker)
                failures.append(ticker)
    return total


def _is_complete(market: Market, latest: datetime | None) -> bool:
    """Whether stored candles reach the close, including the final trading day."""
    return latest is not None and (
        market.close_time is None or latest >= market.close_time
    )


def _traded_since(row: dict, stored: dict | None) -> bool:
    """Whether the stored last trade may be out of date."""
    volume = _field(row, "volume", "fp")
    if volume is not None and float(volume) == 0:
        return False
    recent = _field(row, "volume_24h", "fp")
    if volume is None or recent is None:
        return True
    if stored is None or stored["last_trade_time"] is None:
        return True
    return stored["volume"] != int(float(volume)) or float(recent) > 0


def _reconcile(client: KalshiClient, ticker: str) -> tuple[dict, bool]:
    """Fetch a market that left the open list, and whether it is archived."""
    try:
        return client.get_market(ticker), False
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
    return client.get_historical_market(ticker), True


def _fetch_markets(
    client: KalshiClient,
    series: str,
    tracked: dict[str, dict],
    failures: list[str],
    *,
    daily: bool,
) -> tuple[list[dict], set[str]]:
    """Return market rows and the tickers that only the archive knows."""
    if not daily:
        live = client.list_markets(series_ticker=series)
        known = {row["ticker"] for row in live}
        old = [
            row
            for row in client.list_historical_markets(series)
            if row["ticker"] not in known
        ]
        return live + old, {row["ticker"] for row in old}

    rows = []
    for row in client.list_markets(series_ticker=series, status="active"):
        stored = tracked.get(row["ticker"])
        rows.append((row, stored, _traded_since(row, stored)))
    archived = set()
    # Probe only known markets missing from today's open list.
    for ticker in sorted(tracked.keys() - {row["ticker"] for row, *_ in rows}):
        try:
            row, is_archived = _reconcile(client, ticker)
        except Exception:
            logger.exception("Failed to reconcile Kalshi market %s", ticker)
            failures.append(ticker)
            continue
        if is_archived:
            archived.add(ticker)
        # The trades endpoint does not cover the archive.
        rows.append((row, tracked[ticker], not is_archived))

    refreshed = []
    for row, stored, look_up in rows:
        latest = stored["last_trade_time"] if stored else None
        if look_up:
            try:
                latest = client.get_last_trade_time(row["ticker"]) or latest
            except Exception:
                logger.exception("Failed to fetch last trade for %s", row["ticker"])
                failures.append(row["ticker"])
                continue
        refreshed.append(
            {**row, "last_trade_time": latest or row.get("last_trade_time")}
        )
    return refreshed, archived


def _sync(
    conn: Connection, *, daily: bool, connection_factory: ConnectionFactory | None
) -> dict:
    sync_error = None
    try:
        sync_fomc_meetings(conn)
    except DataRetrievalError as exc:
        sync_error = exc
    meetings = fomc_meeting_ids(get_fomc_meetings(conn))
    if sync_error:
        if not meetings:
            raise sync_error
        logger.warning("FOMC sync failed, using stored meetings: %s", sync_error)
    platform_id = seed_kalshi_platform(conn)
    summary: dict = {"platform_id": platform_id, "series": {}, "failed_markets": []}
    client = KalshiClient()
    with client:
        for ticker in SERIES_TICKERS:
            series_id = upsert_series(
                conn,
                Series(platform_id=platform_id, series_ticker=ticker, title=ticker),
            )
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """SELECT market_ticker, id, volume, last_trade_time
                       FROM pm_markets
                       WHERE series_id = %s
                         AND status IN ('active', 'closed', 'determined')""",
                    (series_id,),
                )
                tracked = {row["market_ticker"]: row for row in cur.fetchall()}
            conn.commit()

            failures: list[str] = []
            raw, archived = _fetch_markets(
                client, ticker, tracked, failures, daily=daily
            )
            settlements: dict[str, Market] = {}
            markets = [parse_market(row, platform_id, series_id) for row in raw]
            metadata = []
            for market in markets:
                if market.close_time:
                    market.fomc_meeting_id = meetings.get(market.close_time.date())
                if market.status == "settled" and market.market_ticker in tracked:
                    # Publish the transition only with its final candles.
                    settlements[market.market_ticker] = market
                else:
                    metadata.append(market)

            market_ids = {name: row["id"] for name, row in tracked.items()}
            market_ids |= upsert_markets(conn, metadata)
            latest = _latest_candles(
                conn, [market_ids[m.market_ticker] for m in markets]
            )
            conn.commit()

            starts: dict[str, int] = {}
            for market in markets:
                name = market.market_ticker
                last = latest.get(market_ids[name])
                # Always recheck a transition, even with a provisional last bar.
                if not daily and (
                    market.status not in {"closed", "settled"}
                    or (name not in settlements and _is_complete(market, last))
                ):
                    continue
                if last:
                    # Cover a one-day revision window and the latest stored bar.
                    start = last - timedelta(days=1)
                    starts[name] = int(start.timestamp())
                elif market.open_time:
                    starts[name] = int(market.open_time.timestamp())
                else:
                    starts[name] = FIRST_MARKET_TS
            count = _sync_candles(
                conn,
                client,
                starts,
                market_ids,
                archived=archived,
                settlements=settlements,
                failures=failures,
                connection_factory=connection_factory,
            )
            summary["series"][ticker] = {
                "series_id": series_id,
                "markets": len(raw),
                "candlesticks": count,
                "failed_markets": failures,
                "failed_count": len(failures),
            }
            summary["failed_markets"].extend(failures)
    summary["failed_count"] = len(summary["failed_markets"])
    return summary


def backfill(
    conn: Connection, *, connection_factory: ConnectionFactory | None = None
) -> dict:
    """Sync all metadata and resume incomplete closed or settled histories."""
    return _sync(conn, daily=False, connection_factory=connection_factory)


def daily_refresh(
    conn: Connection, *, connection_factory: ConnectionFactory | None = None
) -> dict:
    """Refresh open markets and reconcile previously tracked contracts."""
    return _sync(conn, daily=True, connection_factory=connection_factory)
