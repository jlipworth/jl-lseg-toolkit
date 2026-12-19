"""HTTP client for Polymarket public market-data endpoints."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from .._http import (
    HTTPTransport,
    Pagination,
    cursor_rows,
    offset_pages,
    validate_limits,
)

logger = logging.getLogger(__name__)

POLYMARKET_GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
POLYMARKET_DATA_BASE_URL = "https://data-api.polymarket.com"
POLYMARKET_CLOB_BASE_URL = "https://clob.polymarket.com"
DEFAULT_TIMEOUT = 30.0
MAX_RETRIES = 3
THROTTLE_INTERVAL = 0.06
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; jl-lseg-toolkit/0.1.0; +https://github.com/jlipworth/jl-lseg-toolkit)",
    "Accept": "application/json",
}


class PolymarketClient(HTTPTransport):
    """Client for Polymarket public read-only APIs."""

    def __init__(
        self,
        gamma_base_url: str = POLYMARKET_GAMMA_BASE_URL,
        data_base_url: str = POLYMARKET_DATA_BASE_URL,
        clob_base_url: str = POLYMARKET_CLOB_BASE_URL,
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
            headers=DEFAULT_HEADERS,
        )
        self.gamma_base_url = gamma_base_url.rstrip("/")
        self.data_base_url = data_base_url.rstrip("/")
        self.clob_base_url = clob_base_url.rstrip("/")

    def _request(
        self,
        *,
        base_url: str,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        return self._get_json(f"{base_url}{path}", params)

    def _gamma_rows(
        self, path: str, limit: int, max_pages: int | None, **filters: Any
    ) -> list[dict]:
        params = {
            k: str(v).lower() if isinstance(v, bool) else v
            for k, v in filters.items()
            if v is not None
        }

        def fetch(offset: int) -> list[dict]:
            data = self._request(
                base_url=self.gamma_base_url,
                path=path,
                params={**params, "limit": limit, "offset": offset},
            )
            return data if isinstance(data, list) else data.get("data", [])

        return [
            row
            for page in offset_pages(fetch, limit, max_pages, Pagination())
            for row in page
        ]

    def list_markets(
        self,
        *,
        limit: int = 100,
        closed: bool | None = None,
        active: bool | None = None,
        archived: bool | None = None,
        slug: str | None = None,
        tag_id: int | None = None,
        related_tags: bool | None = None,
        exclude_tag_id: int | None = None,
        order: str | None = None,
        ascending: bool | None = None,
        max_pages: int | None = None,
    ) -> list[dict]:
        """
        Fetch Polymarket Gamma markets, handling offset pagination.
        """
        return self._gamma_rows(
            "/markets",
            limit,
            max_pages,
            closed=closed,
            active=active,
            archived=archived,
            slug=slug,
            tag_id=tag_id,
            related_tags=related_tags,
            exclude_tag_id=exclude_tag_id,
            order=order,
            ascending=ascending,
        )

    def list_events(
        self,
        *,
        limit: int = 100,
        closed: bool | None = None,
        active: bool | None = None,
        archived: bool | None = None,
        slug: str | None = None,
        tag_id: int | None = None,
        related_tags: bool | None = None,
        exclude_tag_id: int | None = None,
        order: str | None = None,
        ascending: bool | None = None,
        max_pages: int | None = None,
    ) -> list[dict]:
        """Fetch Polymarket Gamma events, handling offset pagination."""
        return self._gamma_rows(
            "/events",
            limit,
            max_pages,
            closed=closed,
            active=active,
            archived=archived,
            slug=slug,
            tag_id=tag_id,
            related_tags=related_tags,
            exclude_tag_id=exclude_tag_id,
            order=order,
            ascending=ascending,
        )

    def list_tags(
        self,
        *,
        limit: int = 100,
        max_pages: int | None = None,
    ) -> list[dict]:
        """Fetch Polymarket Gamma tags, handling offset pagination."""
        return self._gamma_rows(
            "/tags",
            limit,
            max_pages,
        )

    def search_public(
        self,
        query: str,
        *,
        limit_per_type: int = 10,
        search_tags: bool = True,
        search_profiles: bool = False,
    ) -> dict:
        """Search public Polymarket entities such as events and tags."""
        validate_limits(limit_per_type)
        data = self._request(
            base_url=self.gamma_base_url,
            path="/public-search",
            params={
                "q": query,
                "limit_per_type": limit_per_type,
                "search_tags": str(search_tags).lower(),
                "search_profiles": str(search_profiles).lower(),
            },
        )
        return data if isinstance(data, dict) else {}

    def list_simplified_markets(
        self,
        *,
        next_cursor: str = "MA==",
        max_pages: int | None = None,
    ) -> list[dict]:
        """Fetch public CLOB simplified markets, handling cursor pagination."""

        def fetch(cursor: str | None) -> tuple[list[dict], str | None]:
            data = self._request(
                base_url=self.clob_base_url,
                path="/simplified-markets",
                params={"next_cursor": cursor},
            )
            continuation = data.get("next_cursor")
            return data.get(
                "data", []
            ), None if continuation == "LTE=" else continuation

        return cursor_rows(fetch, cursor=next_cursor, max_pages=max_pages)

    def get_trades(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        market: str | list[str] | None = None,
        condition_id: str | None = None,
        event_slug: str | None = None,
        outcome: str | None = None,
        side: str | None = None,
        taker_only: bool = True,
    ) -> list[dict]:
        """Fetch recent public trades.

        Notes:
        - The publicly documented market filter is `market=<condition_id>` with
          optional offset pagination.
        - `condition_id` is kept as a compatibility alias for callers in this
          repo and is translated into the documented `market` parameter.
        - `event_slug` and `outcome` are accepted for backward compatibility
          with earlier code but are not sent because they are not part of the
          documented public query contract.
        """
        del event_slug, outcome
        validate_limits(limit)

        params: dict[str, Any] = {"limit": limit, "offset": offset}
        market_param = market or condition_id
        if isinstance(market_param, list):
            params["market"] = ",".join(str(value) for value in market_param)
        elif market_param:
            params["market"] = market_param
        if side:
            params["side"] = side
        params["takerOnly"] = str(taker_only).lower()

        data = self._request(
            base_url=self.data_base_url,
            path="/trades",
            params=params,
        )
        trades = data if isinstance(data, list) else data.get("data", [])
        logger.debug("Fetched %d Polymarket trades", len(trades))
        return trades

    def get_last_trade_time(
        self,
        *,
        condition_id: str | None = None,
        event_slug: str | None = None,
        outcome: str | None = None,
    ) -> datetime | None:
        """Fetch the timestamp of the most recent public trade, if any."""
        trades = self.get_trades(
            limit=1,
            offset=0,
            condition_id=condition_id,
            event_slug=event_slug,
            outcome=outcome,
        )
        if not trades:
            return None

        raw_ts = trades[0].get("timestamp")
        if raw_ts is None:
            return None

        if isinstance(raw_ts, str) and raw_ts.isdigit():
            raw_ts = int(raw_ts)

        if isinstance(raw_ts, (int, float)):
            return datetime.fromtimestamp(raw_ts, tz=UTC)

        if isinstance(raw_ts, str):
            return datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))

        return None
