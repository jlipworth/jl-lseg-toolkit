"""Kalshi data extraction orchestrator.

Handles historical backfill and daily refresh of prediction market data.
Follows FK dependency order: platform → series → markets → candlesticks.
"""

import logging
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from lseg_toolkit.timeseries.fomc import sync_fomc_meetings
from lseg_toolkit.timeseries.fomc.storage import get_fomc_meetings
from lseg_toolkit.timeseries.prediction_markets.kalshi.client import KalshiClient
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

logger = logging.getLogger(__name__)

SERIES_TICKERS = ["KXFED", "KXFEDDECISION", "KXRATECUTCOUNT"]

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

    # Parse timestamps
    open_time = None
    if raw.get("open_time"):
        open_time = datetime.fromisoformat(raw["open_time"].replace("Z", "+00:00"))

    close_time = None
    if raw.get("close_time"):
        close_time = datetime.fromisoformat(raw["close_time"].replace("Z", "+00:00"))

    last_trade_time = None
    last_trade_time_raw = raw.get("last_trade_time")
    if isinstance(last_trade_time_raw, datetime):
        last_trade_time = last_trade_time_raw
    elif isinstance(last_trade_time_raw, str):
        last_trade_time = datetime.fromisoformat(
            last_trade_time_raw.replace("Z", "+00:00")
        )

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
        open_time=open_time,
        close_time=close_time,
        **({"status": status} if status else {}),
        result=raw.get("result") or None,
        settlement_value=_get_price(raw, "settlement_value"),
        last_price=float(last_price) if last_price is not None else None,
        last_trade_time=last_trade_time,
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
    ts = datetime.fromtimestamp(raw["end_period_ts"], tz=UTC)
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


def link_fomc_meeting(
    conn: psycopg.Connection[dict[str, Any]],
    close_time: datetime,
) -> int | None:
    """
    Find the FOMC meeting ID matching a market's close_time date.

    Returns:
        Meeting ID if found, None otherwise.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT id FROM fomc_meetings WHERE meeting_date = %s",
            (close_time.date(),),
        )
        result = cur.fetchone()
        return result["id"] if result else None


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


def _fetch_candlesticks_for_markets(
    conn: Connection,
    client: KalshiClient,
    series_ticker: str,
    market_tickers: list[str],
    market_ids: list[int],
    *,
    connection_factory: ConnectionFactory | None = None,
    start_times: dict[int, int] | None = None,
    failed_markets: list[str] | None = None,
    settlements: dict[int, Market] | None = None,
) -> int:
    """Commit each market separately so a failed write can be retried."""
    total = 0
    for ticker, market_id in zip(market_tickers, market_ids, strict=True):
        try:
            raw = client.get_candlesticks(
                series_ticker=series_ticker,
                market_ticker=ticker,
                start_ts=(start_times or {}).get(market_id),
            )
            candles = [parse_candlestick(c, market_id) for c in raw]
            settlement = (settlements or {}).get(market_id)
            if settlement is not None and settlement.last_trade_time is not None:
                # The candle endpoint can lag settlement. A successful HTTP
                # response alone does not confirm coverage of the last trade.
                final_trade = settlement.last_trade_time
                if not any(c.ts >= final_trade for c in candles):
                    raise ValueError("Candle history does not cover the final trade")
            if not candles:
                if settlement is None:
                    continue
                if (settlement.volume or 0) > 0:
                    raise ValueError("No candles returned for a traded settlement")
            with (
                connection_factory() if connection_factory else _writer(conn)
            ) as write_conn:
                count = upsert_candlesticks(write_conn, candles)
                if settlement is not None:
                    # Leave the market on the next refresh's watch list if
                    # either the fetch or the final candle transaction fails.
                    upsert_market(write_conn, settlement)
            total += count
        except Exception:
            logger.exception("Failed to refresh Kalshi candles for %s", ticker)
            if failed_markets is None:
                raise
            failed_markets.append(ticker)
    return total


def _filter_markets_missing_candlesticks(
    conn: Connection,
    market_tickers: list[str],
    market_ids: list[int],
    *,
    latest: dict[int, datetime] | None = None,
    closed_at: dict[int, datetime] | None = None,
) -> tuple[list[str], list[int]]:
    """Resume incomplete histories, including a missing final trading day."""
    if latest is None:
        latest = _latest_candles(conn, market_ids)
    tickers, ids = [], []
    for ticker, mid in zip(market_tickers, market_ids, strict=True):
        close = (closed_at or {}).get(mid)
        if mid not in latest or (close is not None and latest[mid] < close):
            tickers.append(ticker)
            ids.append(mid)
    return tickers, ids


def _fetch_markets(
    client: KalshiClient,
    ticker: str,
    tracked: dict[str, int],
    failures: list[str],
    *,
    daily: bool,
) -> list[dict]:
    if not daily:
        return client.list_markets(series_ticker=ticker)

    rows = client.list_markets(series_ticker=ticker, status="active")
    # Probe only known markets missing from today's open list.
    for missing in sorted(tracked.keys() - {row["ticker"] for row in rows}):
        try:
            rows.append(client.get_market(missing))
        except Exception:
            logger.exception("Failed to reconcile Kalshi market %s", missing)
            failures.append(missing)
    refreshed = []
    for row in rows:
        try:
            latest = client.get_last_trade_time(row["ticker"])
        except Exception:
            logger.exception("Failed to fetch last trade for %s", row["ticker"])
            failures.append(row["ticker"])
            continue
        refreshed.append(
            {**row, "last_trade_time": latest or row.get("last_trade_time")}
        )
    return refreshed


def _sync(
    conn: Connection, *, daily: bool, connection_factory: ConnectionFactory | None
) -> dict:
    sync_fomc_meetings(conn)
    meetings = {row["meeting_date"]: row["id"] for row in get_fomc_meetings(conn)}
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
                    """SELECT market_ticker, id FROM pm_markets
                       WHERE series_id = %s
                         AND status IN ('active', 'closed', 'determined')""",
                    (series_id,),
                )
                tracked = {row["market_ticker"]: row["id"] for row in cur.fetchall()}
            conn.commit()

            failures: list[str] = []
            raw = _fetch_markets(client, ticker, tracked, failures, daily=daily)
            starts: dict[int, int] = {}
            candidates: dict[int, str] = {}
            closed_at: dict[int, datetime] = {}
            settlements: dict[int, Market] = {}
            markets = [parse_market(row, platform_id, series_id) for row in raw]
            metadata = []
            for market in markets:
                if market.close_time:
                    market.fomc_meeting_id = meetings.get(market.close_time.date())
                if market.status == "settled" and market.market_ticker in tracked:
                    # Publish the transition only with its final candles.
                    settlements[tracked[market.market_ticker]] = market
                else:
                    metadata.append(market)

            market_ids = tracked | upsert_markets(conn, metadata)
            for market in markets:
                if daily or market.status in {"closed", "settled"}:
                    mid = market_ids[market.market_ticker]
                    candidates[mid] = market.market_ticker
                    if market.open_time:
                        starts[mid] = int(market.open_time.timestamp())
                    if market.close_time:
                        closed_at[mid] = market.close_time

            ids = list(candidates)
            tickers = list(candidates.values())
            latest = _latest_candles(conn, ids)
            conn.commit()
            # Cover a one-day revision window, including the latest stored bar.
            for mid, last in latest.items():
                starts[mid] = int((last - timedelta(days=1)).timestamp())
            if not daily:
                # Always recheck a transition, even with a provisional last bar.
                tickers, ids = _filter_markets_missing_candlesticks(
                    conn,
                    tickers,
                    ids,
                    latest={k: v for k, v in latest.items() if k not in settlements},
                    closed_at=closed_at,
                )
            count = _fetch_candlesticks_for_markets(
                conn,
                client,
                ticker,
                tickers,
                ids,
                connection_factory=connection_factory,
                start_times=starts,
                failed_markets=failures,
                settlements=settlements,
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
