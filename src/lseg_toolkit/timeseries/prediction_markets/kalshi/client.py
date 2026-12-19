"""HTTP client for Kalshi public API (v2)."""

import logging
import time
from collections.abc import Callable
from datetime import datetime

import httpx

from .._http import HTTPTransport, cursor_rows, validate_limits

logger = logging.getLogger(__name__)

KALSHI_BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
DEFAULT_TIMEOUT = 30.0
MAX_RETRIES = 3  # Number of retries after initial attempt (4 total attempts max)
THROTTLE_INTERVAL = 0.06  # ~16 req/sec, under the 20/sec limit

_STATUS_ALIASES = {
    "active": "open",
    "open": "open",
    "closed": "closed",
    "settled": "settled",
}


class KalshiClient(HTTPTransport):
    """Client for Kalshi public market data API.

    No authentication required for read endpoints.
    Rate limited to 20 reads/sec (basic tier).
    """

    def __init__(
        self,
        base_url: str = KALSHI_BASE_URL,
        *,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(
            http_client=http_client,
            sleep=sleep or time.sleep,
            clock=clock or time.monotonic,
            timeout=DEFAULT_TIMEOUT,
            interval=THROTTLE_INTERVAL,
            retries=MAX_RETRIES,
        )
        self.base_url = base_url

    def _request(self, path: str, params: dict | None = None) -> dict:
        return self._get_json(f"{self.base_url}{path}", params)

    def get_market(self, ticker: str) -> dict:
        """Reconcile a known market that left the open-market listing."""
        return self._request(f"/markets/{ticker}")["market"]

    def list_markets(
        self,
        series_ticker: str,
        status: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        """
        Fetch all markets for a series, handling pagination.

        Args:
            series_ticker: e.g. 'KXFED', 'KXFEDDECISION', 'KXRATECUTCOUNT'
            status: Optional filter: 'active', 'closed', 'settled'
            limit: Page size (max 200).

        Returns:
            List of market dicts from Kalshi API.
        """
        validate_limits(limit)

        def fetch(cursor: str | None) -> tuple[list[dict], str | None]:
            params: dict = {
                "series_ticker": series_ticker,
                "limit": limit,
            }
            if status:
                params["status"] = _STATUS_ALIASES.get(status, status)
            if cursor:
                params["cursor"] = cursor

            data = self._request("/markets", params=params)
            return data.get("markets", []), data.get("cursor")

        return cursor_rows(fetch)

    def get_candlesticks(
        self,
        series_ticker: str,
        market_ticker: str,
        start_ts: int | None = None,
        end_ts: int | None = None,
        period_interval: int = 1440,
    ) -> list[dict]:
        """
        Fetch daily candlesticks for a market.

        Args:
            series_ticker: Parent series ticker.
            market_ticker: Market ticker.
            start_ts: Start unix timestamp. Defaults to 2021-07-01 (first KXFED market).
            end_ts: End unix timestamp. Defaults to now.
            period_interval: Candle interval in minutes. 1440 = daily.

        Returns:
            List of candlestick dicts from Kalshi API.
        """
        if start_ts is None:
            # 2021-07-01 00:00:00 UTC — before the first Kalshi Fed market
            start_ts = 1625097600
        if end_ts is None:
            end_ts = int(time.time())

        params = {
            "start_ts": start_ts,
            "end_ts": end_ts,
            "period_interval": period_interval,
        }

        data = self._request(
            f"/series/{series_ticker}/markets/{market_ticker}/candlesticks",
            params=params,
        )
        candles = data.get("candlesticks", [])

        if candles:
            logger.debug("Fetched %d candlesticks for %s", len(candles), market_ticker)
        return candles

    def get_trades(self, market_ticker: str, limit: int = 1) -> list[dict]:
        """Fetch recent trades for a market, newest first."""
        validate_limits(limit)
        data = self._request(
            "/markets/trades",
            params={"ticker": market_ticker, "limit": limit},
        )
        trades = data.get("trades", [])
        if trades:
            logger.debug("Fetched %d trades for %s", len(trades), market_ticker)
        return trades

    def get_last_trade_time(self, market_ticker: str) -> datetime | None:
        """Fetch the most recent trade timestamp for a market, if any."""
        trades = self.get_trades(market_ticker=market_ticker, limit=1)
        if not trades:
            return None
        created_time = trades[0].get("created_time")
        if not created_time:
            return None
        return datetime.fromisoformat(created_time.replace("Z", "+00:00"))
