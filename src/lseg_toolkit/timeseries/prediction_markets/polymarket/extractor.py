"""Polymarket extraction orchestrator.

Supports metadata ingest, active-market refresh, targeted Fed/macro discovery,
and explicit/manual trade-derived candlestick backfill.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Iterator
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row

from lseg_toolkit.timeseries.fomc.storage import get_fomc_meetings

from .._http import Pagination
from ..models import Market, Series
from ..schema import seed_polymarket_platform
from ..storage import (
    MARKET_BATCH_SIZE,
    upsert_candlesticks,
    upsert_markets,
    upsert_series,
)
from .client import PolymarketClient
from .resolution import (
    FED_DISCOVERY_QUERIES,
    is_macro_resolution_candidate,
    resolve_market_family,
    suggest_fomc_meeting_id,
)
from .trades import (
    aggregate_condition_candles,
    get_last_trade_times_by_token,
    iter_condition_trades,
)

logger = logging.getLogger(__name__)


def _parse_json_list(value: str | list | None) -> list:
    """Parse a Polymarket field that may be a JSON string or already a list."""
    if isinstance(value, list):
        return value
    if not isinstance(value, str):
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _parse_datetime(value: str | None) -> datetime | None:
    """Parse ISO8601 timestamps used by Polymarket."""
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _coerce_int(value: Any) -> int | None:
    """Coerce numeric-ish values to int, rounding when needed."""
    if isinstance(value, str):
        try:
            return round(float(value))
        except ValueError:
            return None
    return round(float(value)) if isinstance(value, (int, float)) else None


def _matches_status(row: dict, active: bool | None, closed: bool | None) -> bool:
    """Search may omit event flags. Apply known flags at both levels."""
    return all(
        expected is None
        or row.get(key) is None
        or str(row[key]).lower() == str(expected).lower()
        for key, expected in (("active", active), ("closed", closed))
    )


def is_fed_discovery_match(raw: dict[str, Any]) -> bool:
    """Return True when an event/market looks Fed or macro related."""
    return is_macro_resolution_candidate(raw)


def _event_stub(event: dict[str, Any]) -> dict[str, Any]:
    """Extract the event metadata we need to attach to nested markets."""
    return {
        key: event.get(key)
        for key in ("slug", "title", "startDate", "endDate", "category")
    }


def extract_event_markets(events: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten discovered event rows into market rows with attached event context."""
    flattened: list[dict[str, Any]] = []
    seen_condition_ids: set[str] = set()

    for event in events:
        if not isinstance(event, dict):
            continue
        event_stub = _event_stub(event)
        for market in event.get("markets") or []:
            if not isinstance(market, dict):
                continue
            condition_id = market.get("conditionId")
            if not isinstance(condition_id, str) or condition_id in seen_condition_ids:
                continue

            flattened.append({**market, "events": [event_stub]})
            seen_condition_ids.add(condition_id)

    return flattened


def _macro_tag_ids(tags: Iterable[dict]) -> set[int]:
    return {
        tag["id"]
        for tag in tags
        if isinstance(tag, dict)
        and isinstance(tag.get("id"), int)
        and is_macro_resolution_candidate({"tags": [tag]})
    }


def _discovery_rows(
    client: PolymarketClient,
    queries: Iterable[str],
    limit_per_type: int,
    max_event_pages: int,
    active: bool | None,
    closed: bool | None,
) -> Iterator[dict]:
    tag_ids: set[int] = set()
    for query in queries:
        payload = client.search_public(str(query), limit_per_type=limit_per_type)
        yield from payload.get("events") or []
        tag_ids.update(_macro_tag_ids(payload.get("tags") or []))
    tag_ids.update(_macro_tag_ids(client.list_tags(limit=500, max_pages=1)))
    for tag_id in sorted(tag_ids):
        yield from client.list_events(
            tag_id=tag_id,
            related_tags=True,
            active=active,
            closed=closed,
            order="volume",
            ascending=False,
            max_pages=max_event_pages,
        )


def _matching_event(row: dict, active: bool | None, closed: bool | None) -> dict | None:
    if not isinstance(row, dict) or not is_fed_discovery_match(row):
        return None
    if not _matches_status(row, active, closed):
        return None
    if not row.get("markets") or (active is None and closed is None):
        return row
    markets = [
        market
        for market in row["markets"]
        if isinstance(market, dict) and _matches_status(market, active, closed)
    ]
    return {**row, "markets": markets} if markets else None


def discover_fed_events(
    client: PolymarketClient | None = None,
    *,
    queries: Iterable[str] = FED_DISCOVERY_QUERIES,
    limit_per_type: int = 10,
    max_event_pages: int = 1,
    active: bool | None = None,
    closed: bool | None = None,
) -> list[dict[str, Any]]:
    """Discover Fed/macro-relevant Polymarket events via search + tag expansion."""
    events_by_slug: dict[str, dict[str, Any]] = {}
    api = client if client is not None else PolymarketClient()
    with api if client is None else nullcontext():
        rows = _discovery_rows(
            api, queries, limit_per_type, max_event_pages, active, closed
        )
        for row in rows:
            event = _matching_event(row, active, closed)
            if event is None:
                continue
            slug = event.get("slug") or event.get("ticker") or event.get("id")
            if slug:
                events_by_slug[str(slug)] = event

    discovered = sorted(
        events_by_slug.values(),
        key=lambda row: (
            float(row.get("volume24hr") or 0),
            float(row.get("volume") or 0),
            str(row.get("slug") or ""),
        ),
        reverse=True,
    )
    logger.info("Discovered %d Fed/macro Polymarket events", len(discovered))
    return discovered


def discover_fed_markets(
    client: PolymarketClient | None = None,
    *,
    queries: Iterable[str] = FED_DISCOVERY_QUERIES,
    limit_per_type: int = 10,
    max_event_pages: int = 1,
    active: bool | None = None,
    closed: bool | None = None,
) -> list[dict[str, Any]]:
    """Discover Fed/macro-relevant market rows with event context attached."""
    events = discover_fed_events(
        client=client,
        queries=queries,
        limit_per_type=limit_per_type,
        max_event_pages=max_event_pages,
        active=active,
        closed=closed,
    )
    return extract_event_markets(events)


def _get_fomc_meeting_id_map(conn: psycopg.Connection[dict[str, Any]] | None) -> dict:
    """Build a date -> meeting id lookup for dry-run linkage suggestions."""
    if conn is None:
        return {}
    return {
        row["meeting_date"]: row["id"]
        for row in get_fomc_meetings(conn)
        if row.get("meeting_date") is not None and row.get("id") is not None
    }


def discover_fed_event_summaries(
    conn: psycopg.Connection[dict[str, Any]] | None = None,
    client: PolymarketClient | None = None,
    *,
    queries: Iterable[str] = FED_DISCOVERY_QUERIES,
    limit_per_type: int = 10,
    max_event_pages: int = 1,
    active: bool | None = None,
    closed: bool | None = None,
) -> list[dict[str, Any]]:
    """Suggest families and FOMC links for manual review without writing them."""
    events = discover_fed_events(
        client=client,
        queries=queries,
        limit_per_type=limit_per_type,
        max_event_pages=max_event_pages,
        active=active,
        closed=closed,
    )
    fomc_ids_by_date = _get_fomc_meeting_id_map(conn)

    summaries: list[dict[str, Any]] = []
    for event in events:
        resolution = resolve_market_family(event)
        close_time = _parse_datetime(event.get("endDate"))
        summaries.append(
            {
                "event_slug": event.get("slug"),
                "title": event.get("title"),
                "close_date": close_time.date() if close_time else None,
                "family": resolution.family,
                "is_macro_candidate": resolution.is_macro_candidate,
                "is_fomc_link_candidate": resolution.is_fomc_link_candidate,
                "suggested_fomc_meeting_id": suggest_fomc_meeting_id(
                    close_time,
                    resolution,
                    fomc_ids_by_date,
                ),
                "reason": resolution.reason,
            }
        )

    summaries.sort(
        key=lambda row: (
            row["close_date"] is None,
            row["close_date"] or datetime.max.date(),
            str(row["event_slug"] or ""),
        )
    )
    return summaries


def build_market_ticker(condition_id: str, token_id: str) -> str:
    """Build a stable synthetic market ticker for a Polymarket token."""
    return f"POLY:{condition_id}:{token_id}"


def normalize_status(raw: dict, simplified: dict | None = None) -> str:
    """Map Polymarket market booleans into our generic market statuses."""
    if simplified and simplified.get("closed") and not simplified.get("active", True):
        return "settled"
    if str(raw.get("umaResolutionStatus", "")).lower() == "resolved":
        return "settled"
    return "closed" if raw.get("closed") or raw.get("archived") else "active"


def _first_event(raw: dict) -> dict:
    events = raw.get("events")
    return events[0] if events else {}


def parse_series(raw: dict, platform_id: int) -> Series:
    """Parse a Polymarket Gamma market row into a series bucket."""
    event = _first_event(raw)
    series_ticker = (
        event.get("slug")
        or raw.get("eventSlug")
        or raw.get("slug")
        or raw["conditionId"]
    )
    title = (
        event.get("title") or raw.get("question") or raw.get("title") or series_ticker
    )

    return Series(
        platform_id=platform_id,
        series_ticker=series_ticker,
        title=title,
        category="prediction_markets",
    )


def _token_pairs(raw: dict) -> list[tuple[str, str]]:
    outcomes = _parse_json_list(raw.get("outcomes"))
    tokens = _parse_json_list(raw.get("clobTokenIds"))
    condition = raw.get("conditionId")
    if (
        not isinstance(condition, str)
        or not condition.strip()
        or not outcomes
        or len(tokens) != len(outcomes)
        or any(
            not isinstance(t, (int, str)) or isinstance(t, bool) or not str(t).strip()
            for t in tokens
        )
        or any(not isinstance(o, str) or not o.strip() for o in outcomes)
        or len({str(t).strip() for t in tokens}) != len(tokens)
        or len(set(outcomes)) != len(outcomes)
    ):
        logger.warning("Skipping invalid token/outcome mapping for %s", condition)
        return []
    return [(str(t).strip(), o) for t, o in zip(tokens, outcomes, strict=True)]


def _market_fields(raw: dict, status: str) -> dict[str, Any]:
    """Fields shared by all outcomes of a Gamma condition."""
    event = _first_event(raw)
    condition = raw["conditionId"]
    slug = raw.get("slug")
    volume = _coerce_int(raw.get("volumeNum"))
    return {
        "condition_id": condition,
        "event_ticker": condition,
        "event_slug": event.get("slug") or raw.get("eventSlug"),
        "question_slug": slug,
        "title": raw.get("question") or raw.get("title") or slug or condition,
        "open_time": _parse_datetime(
            event.get("startDate") or raw.get("startDate") or raw.get("startDateIso")
        ),
        "close_time": _parse_datetime(
            event.get("endDate") or raw.get("endDate") or raw.get("endDateIso")
        ),
        "volume": volume if volume is not None else _coerce_int(raw.get("volume")),
        **({"status": status} if status != "active" or raw.get("active") else {}),
    }


def _token_price(prices: list, index: int, token: dict) -> float | None:
    if index < len(prices) and prices[index] is not None:
        return float(prices[index])
    price = token.get("price")
    return float(price) if isinstance(price, (int, float)) else None


def _token_result(token: dict, status: str) -> str | None:
    winner = token.get("winner")
    if winner is True:
        return "yes"
    return "no" if winner is False and status == "settled" else None


def parse_market_tokens(
    raw: dict,
    platform_id: int,
    series_id: int | None = None,
    *,
    simplified: dict | None = None,
    last_trade_times: dict[str, datetime | None] | None = None,
) -> list[Market]:
    """Parse a Polymarket Gamma market row into token-level Market rows."""
    pairs = _token_pairs(raw)
    if not pairs:
        return []
    status = normalize_status(raw, simplified)
    fields = _market_fields(raw, status)
    prices = _parse_json_list(raw.get("outcomePrices"))
    tokens = {
        token["token_id"]: token
        for token in (simplified or {}).get("tokens", [])
        if isinstance(token.get("token_id"), str)
    }

    markets = []
    for index, (token_id, outcome) in enumerate(pairs):
        token = tokens.get(token_id, {})
        markets.append(
            Market(
                platform_id=platform_id,
                series_id=series_id,
                market_ticker=build_market_ticker(raw["conditionId"], token_id),
                platform_market_id=token_id,
                token_id=token_id,
                outcome_label=outcome,
                subtitle=outcome,
                result=_token_result(token, status),
                last_price=_token_price(prices, index, token),
                last_trade_time=(last_trade_times or {}).get(token_id),
                **fields,
            )
        )
    return markets


def parse_markets(
    raw: dict,
    platform_id: int,
    series_id: int | None = None,
    simplified: dict | None = None,
    last_trade_times: dict[str, datetime | None] | None = None,
) -> list[Market]:
    """Compatibility wrapper naming the token-level output rows as markets."""
    return parse_market_tokens(
        raw,
        platform_id=platform_id,
        series_id=series_id,
        simplified=simplified,
        last_trade_times=last_trade_times,
    )


def _persist_markets(
    conn: psycopg.Connection[dict[str, Any]],
    raw_markets: list[dict],
    *,
    simplified: dict[str, dict] | None = None,
    latest: dict[str, dict[str, datetime | None]] | None = None,
) -> dict:
    """Persist a fully fetched snapshot in FK order, without network calls."""
    platform_id = seed_polymarket_platform(conn)
    series_ids: dict[str, int] = {}
    market_count = 0
    pending: list[Market] = []
    for raw in raw_markets:
        condition = str(raw.get("conditionId", ""))
        markets = parse_market_tokens(
            raw,
            platform_id,
            simplified=(simplified or {}).get(condition),
            last_trade_times=(latest or {}).get(condition),
        )
        if not markets:
            continue
        series = parse_series(raw, platform_id)
        if series.series_ticker not in series_ids:
            series_ids[series.series_ticker] = upsert_series(conn, series)
        for market in markets:
            market.series_id = series_ids[series.series_ticker]
            pending.append(market)
            if len(pending) == MARKET_BATCH_SIZE:
                upsert_markets(conn, pending)
                pending = []
        market_count += len(markets)
    if pending:
        upsert_markets(conn, pending)
    conn.commit()
    return {
        "platform_id": platform_id,
        "series": len(series_ids),
        "series_count": len(series_ids),
        "markets": market_count,
        "market_count": market_count,
    }


def backfill(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    max_pages: int | None = None,
) -> dict:
    """Backfill metadata. Use backfill_with_candlesticks for trade bars too."""
    client = PolymarketClient()
    with client:
        raw_markets = client.list_markets(max_pages=max_pages)
    return _persist_markets(conn, raw_markets)


def backfill_fed_discovery(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    queries: Iterable[str] = FED_DISCOVERY_QUERIES,
    limit_per_type: int = 10,
    max_event_pages: int = 1,
    active: bool | None = None,
    closed: bool | None = None,
) -> dict:
    """Backfill targeted Fed/macro markets discovered via search + tag expansion."""
    raw_markets = discover_fed_markets(
        queries=queries,
        limit_per_type=limit_per_type,
        max_event_pages=max_event_pages,
        active=active,
        closed=closed,
    )
    return _persist_markets(conn, raw_markets)


def daily_refresh(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    limit: int | None = None,
    max_pages: int | None = None,
    include_closed: bool = False,
) -> dict:
    """Refresh active Polymarket markets and populate latest trade times."""
    client = PolymarketClient()
    list_kwargs: dict = {"max_pages": max_pages}
    if not include_closed:
        list_kwargs.update(closed=False, active=True)
    if limit is not None:
        list_kwargs["limit"] = limit
    with client:
        raw_markets = client.list_markets(**list_kwargs)
        simplified = {
            row["condition_id"]: row
            for row in client.list_simplified_markets(max_pages=1)
            if isinstance(row.get("condition_id"), str)
        }
        latest = {}
        for raw in raw_markets:
            pairs = _token_pairs(raw)
            if pairs:
                condition = raw["conditionId"]
                latest[condition] = get_last_trade_times_by_token(
                    client, condition_id=condition, token_ids=[t for t, _ in pairs]
                )
    return _persist_markets(conn, raw_markets, simplified=simplified, latest=latest)


def _get_polymarket_markets_for_candles(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    platform_id: int,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Return stored Polymarket token rows that can be used for bar derivation."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id, condition_id, token_id
            FROM pm_markets
            WHERE platform_id = %(platform_id)s
              AND condition_id IS NOT NULL
              AND token_id IS NOT NULL
              AND (%(status)s::text IS NULL OR status = %(status)s)
            ORDER BY condition_id, token_id
            """,
            {"platform_id": platform_id, "status": status},
        )
        return cur.fetchall()


def _missing_candle_ids(
    conn: psycopg.Connection[dict[str, Any]], market_ids: list[int]
) -> set[int]:
    if not market_ids:
        return set()
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT candidate.market_id
            FROM unnest(%(market_ids)s::int[]) AS candidate(market_id)
            WHERE EXISTS (
                SELECT 1 FROM pm_candlesticks c
                WHERE c.market_id = candidate.market_id
            )
            """,
            {"market_ids": market_ids},
        )
        return set(market_ids).difference(row["market_id"] for row in cur.fetchall())


def _filter_condition_groups_missing_candles(
    conn: psycopg.Connection[dict[str, Any]],
    condition_groups: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    """Keep entire conditions if any token is missing candles."""
    missing = _missing_candle_ids(
        conn, [row["id"] for rows in condition_groups.values() for row in rows]
    )
    return {
        condition: rows
        for condition, rows in condition_groups.items()
        if any(row["id"] in missing for row in rows)
    }


def _group_markets_by_condition(
    market_rows: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in market_rows:
        condition_id = row.get("condition_id")
        if not isinstance(condition_id, str) or not condition_id:
            continue
        grouped.setdefault(condition_id, []).append(row)
    return grouped


def backfill_candlesticks(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    status: str | None = None,
    missing_only: bool = True,
    trade_limit: int = 1000,
    max_pages_per_condition: int | None = None,
) -> dict[str, int]:
    """Fetch condition trades, derive token bars, and upsert `pm_candlesticks`.

    This is intentionally explicit/manual for now and does not run implicitly as
    part of metadata ingest.
    """
    with conn.transaction():
        platform_id = seed_polymarket_platform(conn)
        market_rows = _get_polymarket_markets_for_candles(
            conn,
            platform_id=platform_id,
            status=status,
        )
        condition_groups = _group_markets_by_condition(market_rows)
        if missing_only:
            condition_groups = _filter_condition_groups_missing_candles(
                conn, condition_groups
            )

    total_candles = 0
    total_markets = 0
    truncated = 0
    client = PolymarketClient()
    with client:
        for condition_id, rows in condition_groups.items():
            pagination = Pagination()
            trades = iter_condition_trades(
                client,
                condition_id=condition_id,
                limit=trade_limit,
                max_pages=max_pages_per_condition,
                pagination=pagination,
            )
            candles = aggregate_condition_candles(
                trades,
                {str(row["token_id"]): int(row["id"]) for row in rows},
                pagination=pagination,
            )
            covered = {c.market_id for c in candles}
            if not pagination.complete:
                truncated += 1
                # A candle for every token is the missing-only completion signal.
                # Defer a partial batch if it would fill the last remaining gaps.
                uncovered = [row["id"] for row in rows if row["id"] not in covered]
                if not uncovered or not candles:
                    continue
                with conn.transaction():
                    if not _missing_candle_ids(conn, uncovered):
                        continue
            if candles:
                total_markets += len(covered)
                total_candles += upsert_candlesticks(conn, candles)
                conn.commit()

    summary = {
        "platform_id": platform_id,
        "conditions": len(condition_groups),
        "truncated_conditions": truncated,
        "markets": total_markets,
        "candlesticks": total_candles,
    }
    logger.info("Polymarket candlestick backfill complete: %s", summary)
    return summary


def backfill_with_candlesticks(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    metadata_max_pages: int | None = None,
    candle_status: str | None = None,
    missing_only: bool = True,
    trade_limit: int = 1000,
    max_pages_per_condition: int | None = None,
) -> dict[str, Any]:
    """Backfill metadata and then derive and store candlesticks."""
    market_summary = backfill(conn, max_pages=metadata_max_pages)
    candle_summary = backfill_candlesticks(
        conn,
        status=candle_status,
        missing_only=missing_only,
        trade_limit=trade_limit,
        max_pages_per_condition=max_pages_per_condition,
    )
    summary = {
        "platform_id": market_summary.get("platform_id"),
        "markets": market_summary,
        "candlesticks": candle_summary,
    }
    logger.info("Polymarket combined backfill complete: %s", summary)
    return summary


def cleanup_stale_active_statuses(
    conn: psycopg.Connection[dict[str, Any]],
) -> dict[str, int]:
    """Close expired active markets, marking those with results as settled."""
    platform_id = seed_polymarket_platform(conn)

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            UPDATE pm_markets
            SET status = CASE
                    WHEN result IS NOT NULL THEN 'settled'
                    ELSE 'closed'
                END,
                updated_at = NOW()
            WHERE platform_id = %(platform_id)s
              AND status = 'active'
              AND close_time IS NOT NULL
              AND close_time < NOW()
            """,
            {"platform_id": platform_id},
        )

        stale_count = cur.rowcount

    conn.commit()
    summary = {
        "platform_id": platform_id,
        "updated_markets": stale_count,
    }
    logger.info("Polymarket stale-status cleanup complete: %s", summary)
    return summary


parse_token_markets = parse_market_tokens
