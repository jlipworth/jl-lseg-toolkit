"""HTTP client for Polymarket public market-data endpoints."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx

from .._http import HTTPTransport, cursor_rows, validate_limits
from .._normalize import parse_utc_timestamp

logger = logging.getLogger(__name__)

POLYMARKET_GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
POLYMARKET_DATA_BASE_URL = "https://data-api.polymarket.com"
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
        *,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(
            http_client=http_client,
            sleep=sleep,
            clock=clock,
            headers=DEFAULT_HEADERS,
        )
        self.gamma_base_url = gamma_base_url.rstrip("/")
        self.data_base_url = data_base_url.rstrip("/")

    def _request(
        self,
        *,
        base_url: str,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        return self._get_json(f"{base_url}{path}", params)

    def _gamma_rows(
        self, kind: str, limit: int, max_pages: int | None, **filters: Any
    ) -> list[dict]:
        validate_limits(limit, max_pages)
        params = {
            k: str(v).lower() if isinstance(v, bool) else v
            for k, v in filters.items()
            if v is not None
        } | {"limit": limit}

        def fetch(cursor: str | None) -> tuple[list[dict], str | None]:
            data = self._request(
                base_url=self.gamma_base_url,
                path=f"/{kind}/keyset",
                params={**params, "after_cursor": cursor} if cursor else params,
            )
            return data[kind], data.get("next_cursor")

        return cursor_rows(fetch, max_pages=max_pages)

    def list_markets(
        self,
        *,
        limit: int = 100,
        closed: bool | None = None,
        condition_ids: list[str] | None = None,
        slug: str | None = None,
        tag_id: int | None = None,
        related_tags: bool | None = None,
        order: str | None = None,
        ascending: bool | None = None,
        max_pages: int | None = None,
    ) -> list[dict]:
        """
        Fetch Polymarket Gamma markets, following the cursor.

        With ``closed=None``, listing by ``condition_ids`` returns open and
        closed markets; any other listing returns only open ones, because the
        API cannot list both at once. Pages hold at most 100 markets, and a
        request takes about 100 condition IDs.
        """
        return self._gamma_rows(
            "markets",
            limit,
            max_pages,
            closed="any" if closed is None and condition_ids else closed,
            condition_ids=condition_ids,
            slug=slug,
            tag_id=tag_id,
            related_tags=related_tags,
            order=order,
            ascending=ascending,
        )

    def list_events(
        self,
        *,
        limit: int = 100,
        closed: bool | None = None,
        slug: str | None = None,
        tag_id: int | None = None,
        related_tags: bool | None = None,
        exclude_tag_id: int | None = None,
        order: str | None = None,
        ascending: bool | None = None,
        max_pages: int | None = None,
    ) -> list[dict]:
        """
        Fetch Polymarket Gamma events with their markets, following the cursor.

        ``closed=None`` returns open and closed events. Pages hold at most 100.
        """
        return self._gamma_rows(
            "events",
            limit,
            max_pages,
            closed=closed,
            slug=slug,
            tag_id=tag_id,
            related_tags=related_tags,
            exclude_tag_id=exclude_tag_id,
            order=order,
            ascending=ascending,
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

    def get_trades(
        self,
        *,
        condition_id: str | list[str] | None = None,
        limit: int = 100,
        cursor: str | None = None,
        side: str | None = None,
        taker_only: bool = True,
    ) -> tuple[list[dict], str | None]:
        """
        Fetch one page of public trades, newest first.

        Args:
            condition_id: One condition ID, or up to 20.
            limit: Page size (max 1000).
            cursor: Continue after a previous page of the same query.
            side: Optional filter: 'BUY', 'SELL'
            taker_only: Leave out the maker side of each trade.

        Returns:
            The trades, and the cursor of the next page if there is one.
        """
        validate_limits(limit)
        params: dict[str, Any] = {"limit": limit}
        if condition_id:
            params["condition"] = (
                condition_id
                if isinstance(condition_id, str)
                else ",".join(condition_id)
            )
        if side:
            params["side"] = side
        if cursor:
            params["cursor"] = cursor
        params["taker_only"] = str(taker_only).lower()

        data = self._request(
            base_url=self.data_base_url, path="/v2/trades", params=params
        )
        page = data["pagination"]
        logger.debug("Fetched %d Polymarket trades", len(data["data"]))
        return data["data"], page.get("next_cursor") if page["has_more"] else None

    def get_last_trade_time(self, *, condition_id: str) -> datetime | None:
        """Fetch the timestamp of a condition's most recent trade, if any."""
        trades, _ = self.get_trades(limit=1, condition_id=condition_id)
        return parse_utc_timestamp(trades[0].get("timestamp")) if trades else None
