"""Polymarket extraction orchestrator.

Supports metadata ingest, a daily refresh of Fed markets, targeted Fed/macro
discovery, and explicit/manual trade-derived candlestick backfill.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Any

import psycopg
from psycopg.rows import dict_row

from lseg_toolkit.timeseries.fomc.storage import get_fomc_meetings

from .._http import Pagination
from .._normalize import fomc_meeting_ids, parse_timestamp
from ..models import Candlestick, Market, Series
from ..schema import seed_polymarket_platform
from ..storage import (
    MARKET_BATCH_SIZE,
    latest_candle_times,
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

# Polymarket's "Fed Rates" tag
FED_TAG_ID = 100196
# Requests in flight at once, and condition IDs per request (URL length)
MAX_WORKERS = 8
CONDITION_BATCH_SIZE = 100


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
        int(tag["id"])
        for tag in tags
        if isinstance(tag, dict)
        and str(tag.get("id")).isdecimal()
        and is_macro_resolution_candidate({"tags": [tag]})
    }


def _discovery_rows(
    client: PolymarketClient,
    queries: Iterable[str],
    limit_per_type: int,
    max_event_pages: int | None,
    closed: bool | None,
) -> Iterator[dict]:
    """Yield the Fed tag's events, then those of searches and their tags."""
    tag_ids: set[int] = set()
    for query in queries:
        payload = client.search_public(str(query), limit_per_type=limit_per_type)
        yield from payload.get("events") or []
        tag_ids.update(_macro_tag_ids(payload.get("tags") or []))
    for tag_id in [FED_TAG_ID, *sorted(tag_ids - {FED_TAG_ID})]:
        yield from client.list_events(
            tag_id=tag_id,
            related_tags=True,
            closed=closed,
            order="volume",
            ascending=False,
            max_pages=None if tag_id == FED_TAG_ID else max_event_pages,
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
    """Discover Fed/macro-relevant Polymarket events via tags and search.

    The Fed tag is always listed in full. Searches add related events and tags,
    of which ``max_event_pages`` pages are read; pass ``queries=()`` to skip them.
    """
    events_by_slug: dict[str, dict[str, Any]] = {}
    api = client if client is not None else PolymarketClient()
    with api if client is None else nullcontext():
        rows = _discovery_rows(api, queries, limit_per_type, max_event_pages, closed)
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
    fomc_ids_by_date = (
        fomc_meeting_ids(get_fomc_meetings(conn)) if conn is not None else {}
    )

    summaries: list[dict[str, Any]] = []
    for event in events:
        resolution = resolve_market_family(event)
        close_time = parse_timestamp(event.get("endDate"))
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


def normalize_status(raw: dict) -> str:
    """Map Polymarket market booleans into our generic market statuses."""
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


def _market_volume(raw: dict) -> int | None:
    volume = _coerce_int(raw.get("volumeNum"))
    return volume if volume is not None else _coerce_int(raw.get("volume"))


def _market_fields(raw: dict, status: str) -> dict[str, Any]:
    """Fields shared by all outcomes of a Gamma condition."""
    event = _first_event(raw)
    condition = raw["conditionId"]
    slug = raw.get("slug")
    return {
        "condition_id": condition,
        "event_ticker": condition,
        "event_slug": event.get("slug") or raw.get("eventSlug"),
        "question_slug": slug,
        "title": raw.get("question") or raw.get("title") or slug or condition,
        "open_time": parse_timestamp(
            event.get("startDate") or raw.get("startDate") or raw.get("startDateIso")
        ),
        "close_time": parse_timestamp(
            event.get("endDate") or raw.get("endDate") or raw.get("endDateIso")
        ),
        "volume": _market_volume(raw),
        **({"status": status} if status != "active" or raw.get("active") else {}),
    }


def parse_market_tokens(
    raw: dict,
    platform_id: int,
    series_id: int | None = None,
    *,
    last_trade_times: dict[str, datetime | None] | None = None,
) -> list[Market]:
    """Parse a Polymarket Gamma market row into token-level Market rows."""
    pairs = _token_pairs(raw)
    if not pairs:
        return []
    status = normalize_status(raw)
    fields = _market_fields(raw, status)
    prices = _parse_json_list(raw.get("outcomePrices"))

    markets = []
    for index, (token_id, outcome) in enumerate(pairs):
        known = index < len(prices) and prices[index] is not None
        price = float(prices[index]) if known else None
        result = None
        if status == "settled" and price in (0, 1):
            result = "yes" if price else "no"
        markets.append(
            Market(
                platform_id=platform_id,
                series_id=series_id,
                market_ticker=build_market_ticker(raw["conditionId"], token_id),
                platform_market_id=token_id,
                token_id=token_id,
                outcome_label=outcome,
                subtitle=outcome,
                result=result,
                last_price=price,
                last_trade_time=(last_trade_times or {}).get(token_id),
                **fields,
            )
        )
    return markets


def _persist_markets(
    conn: psycopg.Connection[dict[str, Any]],
    raw_markets: list[dict],
    *,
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
        "markets": market_count,
    }


def backfill(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    max_pages: int | None = None,
) -> dict:
    """Backfill metadata of every open market, tens of thousands in all.

    Use backfill_fed_discovery for Fed markets only, and
    backfill_with_candlesticks for trade bars too.
    """
    client = PolymarketClient()
    with client:
        raw_markets = client.list_markets(closed=False, max_pages=max_pages)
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
    """Backfill targeted Fed/macro markets, closed ones too by default."""
    raw_markets = discover_fed_markets(
        queries=queries,
        limit_per_type=limit_per_type,
        max_event_pages=max_event_pages,
        active=active,
        closed=closed,
    )
    return _persist_markets(conn, raw_markets)


def _stored_conditions(
    conn: psycopg.Connection[dict[str, Any]], platform_id: int
) -> dict[str, list[dict[str, Any]]]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT condition_id, token_id, status, volume, last_trade_time
            FROM pm_markets
            WHERE platform_id = %s
            """,
            (platform_id,),
        )
        return _group_markets_by_condition(cur.fetchall())


def _is_settled(rows: list[dict[str, Any]]) -> bool:
    return all(row["status"] == "settled" for row in rows)


def _traded_since(raw: dict, stored: list[dict[str, Any]]) -> bool:
    """Whether the stored last trade times may be out of date."""
    if float(raw.get("volume24hr") or 0) > 0:
        return True
    volume = _market_volume(raw)
    if volume == 0:
        return False
    if not stored or any(row["volume"] != volume for row in stored):
        return True
    # A token may never trade, but one of them must have.
    return not _is_settled(stored) and not any(row["last_trade_time"] for row in stored)


def _run_all[R](
    function: Callable[[str], R], conditions: Collection[str], failures: list[str]
) -> Iterator[tuple[str, R]]:
    """Call a trade request per condition in a few threads; yield results in order."""

    def attempt(condition: str) -> tuple[R] | None:
        try:
            return (function(condition),)
        except Exception:
            logger.exception("Failed to fetch Polymarket trades for %s", condition)
            return None

    pool = ThreadPoolExecutor(MAX_WORKERS)
    try:
        results = pool.map(attempt, conditions)
        for condition, result in zip(conditions, results, strict=True):
            if result is None:
                failures.append(condition)
            else:
                yield condition, result[0]
    finally:
        pool.shutdown(cancel_futures=True)


def daily_refresh(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    max_pages: int | None = None,
    include_closed: bool = False,
    all_markets: bool = False,
) -> dict:
    """Refresh open Fed markets, latest trade times and stored open markets.

    Stored markets that are not settled yet are always updated, also after they
    close or if the listing does not include them.

    Args:
        conn: PostgreSQL connection.
        max_pages: Stop the listing after this many pages of 100.
        include_closed: Also store closed markets that are not stored yet.
        all_markets: List every Polymarket market, not only those of the Fed
            tag. There are tens of thousands, and one request per traded market.
    """
    with conn.transaction():
        stored = _stored_conditions(conn, seed_polymarket_platform(conn))
    pending = {condition for condition, rows in stored.items() if not _is_settled(rows)}
    with PolymarketClient() as client:
        if all_markets:
            listed = client.list_markets(closed=False, max_pages=max_pages)
            if include_closed:
                listed += client.list_markets(closed=True, max_pages=max_pages)
        else:
            listed = extract_event_markets(
                client.list_events(
                    tag_id=FED_TAG_ID,
                    related_tags=True,
                    closed=None if include_closed else False,
                    max_pages=max_pages,
                )
            )
        found = {raw["conditionId"] for raw in listed if raw.get("conditionId")}
        for batch in batched(sorted(pending - found), CONDITION_BATCH_SIZE):
            listed += client.list_markets(condition_ids=list(batch))

        markets: dict[str, dict] = {}
        latest: dict[str, dict[str, datetime | None]] = {}
        traded: dict[str, list[str]] = {}
        for raw in listed:
            condition = raw.get("conditionId")
            closed = normalize_status(raw) != "active"
            if closed and not include_closed and condition not in pending:
                continue
            pairs = _token_pairs(raw)
            if not pairs:
                continue
            condition = str(condition)
            rows = stored.get(condition, [])
            markets[condition] = raw
            # Unchanged times let the upsert accept the new price.
            latest[condition] = {r["token_id"]: r["last_trade_time"] for r in rows}
            if _traded_since(raw, rows):
                traded[condition] = [token for token, _ in pairs]

        failures: list[str] = []
        lookups = _run_all(
            lambda condition: get_last_trade_times_by_token(
                client, condition_id=condition, token_ids=traded[condition]
            ),
            traded,
            failures,
        )
        for condition, times in lookups:
            latest[condition] |= {token: ts for token, ts in times.items() if ts}
    # Storing the new volume without the trade time would hide the trade from
    # the next refresh.
    for condition in failures:
        del markets[condition]
    summary = _persist_markets(conn, list(markets.values()), latest=latest)
    return {**summary, "failed_conditions": failures}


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
            SELECT id, condition_id, token_id, status, last_trade_time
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


def _resume_points(
    groups: dict[str, list[dict[str, Any]]], latest: dict[int, datetime]
) -> dict[str, datetime | None]:
    """Choose where each condition's trades resume, omitting finished ones.

    Bars are stored only for whole days and complete histories, so nothing is
    missing before a condition's newest bar once every token has one. Until then
    the whole history is read (None).
    """
    points: dict[str, datetime | None] = {}
    for condition, rows in groups.items():
        stored = [latest.get(row["id"]) for row in rows]
        newest = max((ts for ts in stored if ts), default=None)
        if newest is None or None in stored:
            points[condition] = None
            continue
        traded = max(
            (row["last_trade_time"] for row in rows if row["last_trade_time"]),
            default=None,
        )
        finished = _is_settled(rows) and traded and traded < newest + timedelta(days=1)
        if not finished:
            points[condition] = newest
    return points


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
) -> dict[str, Any]:
    """Fetch condition trades, derive token bars, and upsert `pm_candlesticks`.

    This is intentionally explicit/manual for now and does not run implicitly as
    part of metadata ingest. Days get a bar once they are over (UTC). By default
    each condition resumes at its newest stored bar; `missing_only=False` reads
    every history again.
    """
    with conn.transaction():
        platform_id = seed_polymarket_platform(conn)
        groups = _group_markets_by_condition(
            _get_polymarket_markets_for_candles(
                conn, platform_id=platform_id, status=status
            )
        )
        resume: dict[str, datetime | None] = dict.fromkeys(groups)
        if missing_only:
            ids = [row["id"] for rows in groups.values() for row in rows]
            resume = _resume_points(groups, latest_candle_times(conn, ids))
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

    def fetch(condition: str) -> tuple[list[Candlestick], bool]:
        pagination = Pagination()
        trades = iter_condition_trades(
            client,
            condition_id=condition,
            limit=trade_limit,
            max_pages=max_pages_per_condition,
            stop_before=resume[condition],
            pagination=pagination,
        )
        candles = aggregate_condition_candles(
            trades,
            {str(row["token_id"]): int(row["id"]) for row in groups[condition]},
            pagination=pagination,
        )
        return [c for c in candles if c.ts < today], pagination.complete

    total_candles = 0
    total_markets = 0
    truncated = 0
    failures: list[str] = []
    with PolymarketClient() as client:
        for condition, (candles, complete) in _run_all(fetch, resume, failures):
            covered = {c.market_id for c in candles}
            if not complete:
                truncated += 1
                # A candle for every token means the history is complete up to
                # its newest bar. Defer a partial batch that would claim so.
                uncovered = {row["id"] for row in groups[condition]} - covered
                with conn.transaction():
                    if uncovered <= latest_candle_times(conn, list(uncovered)).keys():
                        continue
            if candles:
                total_markets += len(covered)
                total_candles += upsert_candlesticks(conn, candles)
                conn.commit()

    summary = {
        "platform_id": platform_id,
        "conditions": len(resume),
        "truncated_conditions": truncated,
        "failed_conditions": failures,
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
