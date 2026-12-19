"""Trade normalization and derived-bar helpers for Polymarket.

These helpers intentionally operate on the documented public Data API trades
endpoint (`market=<condition_id>` + `offset` pagination). Token-level bars are
derived client-side by filtering condition trades by `asset`/token id.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime

import httpx

from lseg_toolkit.timeseries.prediction_markets.models import Candlestick
from lseg_toolkit.timeseries.prediction_markets.polymarket.client import (
    PolymarketClient,
)

from .._http import Pagination, offset_pages, validate_limits


@dataclass(frozen=True)
class PolymarketTrade:
    """Normalized Polymarket trade row."""

    condition_id: str
    token_id: str
    price: float
    size: float
    timestamp: datetime
    side: str | None = None
    outcome_label: str | None = None
    transaction_hash: str | None = None


def parse_trade(raw: dict) -> PolymarketTrade:
    """Parse a public Polymarket trade payload into a normalized trade."""
    raw_ts = raw.get("timestamp")
    if isinstance(raw_ts, str) and raw_ts.isdigit():
        raw_ts = int(raw_ts)
    if isinstance(raw_ts, (int, float)):
        ts = datetime.fromtimestamp(raw_ts, tz=UTC)
    elif isinstance(raw_ts, str):
        ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
    else:
        raise ValueError(f"Unsupported trade timestamp: {raw_ts!r}")

    return PolymarketTrade(
        condition_id=str(raw["conditionId"]),
        token_id=str(raw["asset"]),
        price=float(raw["price"]),
        size=float(raw["size"]),
        timestamp=ts.astimezone(UTC),
        side=str(raw["side"]) if raw.get("side") is not None else None,
        outcome_label=(str(raw["outcome"]) if raw.get("outcome") is not None else None),
        transaction_hash=(
            str(raw["transactionHash"])
            if raw.get("transactionHash") is not None
            else None
        ),
    )


class ConditionTrades(list[PolymarketTrade]):
    """List-compatible trade history with explicit pagination coverage."""

    def __init__(self, trades: Iterable[PolymarketTrade], pagination: Pagination):
        super().__init__(trades)
        self.pagination = pagination

    @property
    def complete(self) -> bool:
        return self.pagination.complete


def iter_condition_trades(
    client: PolymarketClient,
    *,
    condition_id: str,
    pagination: Pagination,
    limit: int = 1000,
    max_pages: int | None = None,
    stop_before: datetime | None = None,
) -> Iterator[PolymarketTrade]:
    """Stream newest-first trades, stopping after the page crossing the cutoff."""

    def fetch(offset: int) -> list[dict]:
        try:
            return client.get_trades(limit=limit, offset=offset, market=condition_id)
        except httpx.HTTPStatusError as exc:
            if offset == 0 or exc.response.status_code != 400:
                raise
            pagination.truncate(f"HTTP 400 for {condition_id} at offset {offset}")
            return []

    for page in offset_pages(fetch, limit, max_pages, pagination):
        crossed_cutoff = False
        for raw in page:
            trade = parse_trade(raw)
            if stop_before is not None and trade.timestamp < stop_before:
                crossed_cutoff = True
            else:
                yield trade
        if crossed_cutoff:
            return


def get_condition_trades(
    client: PolymarketClient,
    *,
    condition_id: str,
    limit: int = 1000,
    max_pages: int | None = None,
    stop_before: datetime | None = None,
) -> ConditionTrades:
    """Return trades and coverage for the requested interval."""
    pagination = Pagination()
    trades = iter_condition_trades(
        client,
        condition_id=condition_id,
        limit=limit,
        max_pages=max_pages,
        stop_before=stop_before,
        pagination=pagination,
    )
    return ConditionTrades(trades, pagination)


def get_last_trade_times_by_token(
    client: PolymarketClient,
    *,
    condition_id: str,
    token_ids: list[str],
    limit: int = 100,
    max_pages: int = 10,
) -> dict[str, datetime | None]:
    """Use the first occurrence of each token in the newest-first feed."""
    validate_limits(limit, max_pages)
    remaining = set(token_ids)
    latest: dict[str, datetime | None] = dict.fromkeys(token_ids)
    if remaining:
        for trade in iter_condition_trades(
            client,
            condition_id=condition_id,
            limit=limit,
            max_pages=max_pages,
            pagination=Pagination(),
        ):
            if trade.token_id in remaining:
                latest[trade.token_id] = trade.timestamp
                remaining.remove(trade.token_id)
                if not remaining:
                    break
    return latest


def _order(trade: PolymarketTrade) -> tuple[datetime, str]:
    return trade.timestamp, trade.transaction_hash or ""


@dataclass
class _DailyBar:
    first: PolymarketTrade
    last: PolymarketTrade
    low: float
    high: float
    volume: float = 0.0
    weighted: float = 0.0

    def add(self, trade: PolymarketTrade) -> None:
        if _order(trade) < _order(self.first):
            self.first = trade
        if _order(trade) >= _order(self.last):
            self.last = trade
        self.low = min(self.low, trade.price)
        self.high = max(self.high, trade.price)
        self.volume += trade.size
        self.weighted += trade.price * trade.size

    def candle(self, market_id: int, day: date) -> Candlestick:
        return Candlestick(
            market_id=market_id,
            ts=datetime(day.year, day.month, day.day, tzinfo=UTC),
            price_open=self.first.price,
            price_close=self.last.price,
            price_high=self.high,
            price_low=self.low,
            price_mean=self.weighted / self.volume if self.volume else None,
            volume=round(self.volume),
        )


def aggregate_condition_candles(
    trades: Iterable[PolymarketTrade],
    market_ids: dict[str, int],
    *,
    pagination: Pagination | None = None,
) -> list[Candlestick]:
    """Build all token bars in one pass, omitting an unverified oldest day."""
    if isinstance(trades, ConditionTrades):
        pagination = trades.pagination
    bars: dict[tuple[str, date], _DailyBar] = {}
    oldest = None
    for trade in trades:
        day = trade.timestamp.astimezone(UTC).date()
        if oldest is None or day < oldest:
            oldest = day
        if trade.token_id not in market_ids:
            continue
        key = trade.token_id, day
        if key not in bars:
            bars[key] = _DailyBar(trade, trade, trade.price, trade.price)
        bars[key].add(trade)

    # Only after exhaustion do we know whether the last page was truncated.
    return [
        bar.candle(market_ids[token], day)
        for (token, day), bar in sorted(bars.items())
        if pagination is None or pagination.complete or day != oldest
    ]


def aggregate_daily_candles(
    trades: Iterable[PolymarketTrade],
    *,
    market_id: int,
    token_id: str,
) -> list[Candlestick]:
    """Compatibility wrapper for a single token's UTC daily bars."""
    return aggregate_condition_candles(trades, {token_id: market_id})
