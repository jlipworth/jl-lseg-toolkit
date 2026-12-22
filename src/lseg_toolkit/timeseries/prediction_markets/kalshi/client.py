"""HTTP client for Kalshi public API (v2)."""

import logging
import time
from collections.abc import Callable
from datetime import datetime

import httpx

from .._http import HTTPTransport, cursor_rows, validate_limits
from .._normalize import parse_utc_timestamp

logger = logging.getLogger(__name__)

KALSHI_BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"

# 2021-07-01 00:00:00 UTC, before the first Kalshi Fed market
FIRST_MARKET_TS = 1625097600

_STATUS_ALIASES = {
    "active": "open",
    "open": "open",
    "closed": "closed",
    "settled": "settled",
}


def _candle_params(
    start_ts: int | None, end_ts: int | None, period_interval: int
) -> dict:
    return {
        "start_ts": FIRST_MARKET_TS if start_ts is None else start_ts,
        "end_ts": int(time.time()) if end_ts is None else end_ts,
        "period_interval": period_interval,
    }


class KalshiClient(HTTPTransport):
    """Client for Kalshi public market data API.

    No authentication required for read endpoints. Kalshi allows a burst of 12
    requests, then 4 a second.

    Markets settled a few months ago move to an archive with its own endpoints
    (the ``historical`` methods); the live ones no longer know them.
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
            sleep=sleep,
            clock=clock,
            # Slightly below the limit, to avoid rejections from jitter.
            interval=0.26,
            burst=10,
        )
        self.base_url = base_url

    def _request(self, path: str, params: dict | None = None) -> dict:
        return self._get_json(f"{self.base_url}{path}", params)

    def get_market(self, ticker: str) -> dict:
        """Reconcile a known market that left the open-market listing."""
        return self._request(f"/markets/{ticker}")["market"]

    def get_historical_market(self, ticker: str) -> dict:
        """Fetch one archived market."""
        return self._request(f"/historical/markets/{ticker}")["market"]

    def list_markets(
        self,
        series_ticker: str,
        status: str | None = None,
        limit: int = 1000,
    ) -> list[dict]:
        """
        Fetch all markets for a series, handling pagination.

        Args:
            series_ticker: e.g. 'KXFED', 'KXFEDDECISION', 'KXRATECUTCOUNT'
            status: Optional filter: 'active', 'closed', 'settled'
            limit: Page size (max 1000).

        Returns:
            List of market dicts from Kalshi API.
        """
        params: dict = {"series_ticker": series_ticker, "limit": limit}
        if status:
            params["status"] = _STATUS_ALIASES.get(status, status)
        return self._list("/markets", params)

    def list_historical_markets(
        self, series_ticker: str, limit: int = 1000
    ) -> list[dict]:
        """Fetch all archived markets for a series."""
        return self._list(
            "/historical/markets", {"series_ticker": series_ticker, "limit": limit}
        )

    def _list(self, path: str, params: dict) -> list[dict]:
        validate_limits(params["limit"])

        def fetch(cursor: str | None) -> tuple[list[dict], str | None]:
            data = self._request(
                path, params={**params, "cursor": cursor} if cursor else params
            )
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
        data = self._request(
            f"/series/{series_ticker}/markets/{market_ticker}/candlesticks",
            params=_candle_params(start_ts, end_ts, period_interval),
        )
        candles = data.get("candlesticks", [])

        if candles:
            logger.debug("Fetched %d candlesticks for %s", len(candles), market_ticker)
        return candles

    def get_candlesticks_batch(
        self,
        market_tickers: list[str],
        start_ts: int | None = None,
        end_ts: int | None = None,
        period_interval: int = 1440,
    ) -> dict[str, list[dict]]:
        """
        Fetch candlesticks for several live markets in one request.

        Kalshi accepts up to 100 tickers and 10,000 candles (tickers times
        periods) per request, and leaves tickers it does not know out of the
        response.
        """
        data = self._request(
            "/markets/candlesticks",
            params={
                "market_tickers": ",".join(market_tickers),
                **_candle_params(start_ts, end_ts, period_interval),
            },
        )
        return {row["market_ticker"]: row["candlesticks"] for row in data["markets"]}

    def get_historical_candlesticks(
        self,
        market_ticker: str,
        start_ts: int | None = None,
        end_ts: int | None = None,
        period_interval: int = 1440,
    ) -> list[dict]:
        """Fetch candlesticks for an archived market."""
        return self._request(
            f"/historical/markets/{market_ticker}/candlesticks",
            params=_candle_params(start_ts, end_ts, period_interval),
        )["candlesticks"]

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
        return parse_utc_timestamp(trades[0].get("created_time"))
