"""
Treasury Fiscal Data API client for fetching historical note/bond data.

Used to reconstruct historical deliverable baskets for bond basis analysis.
"""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from typing import Any

import httpx
from dateutil.relativedelta import relativedelta  # type: ignore[import-untyped]

from lseg_toolkit.exceptions import DataRetrievalError

logger = logging.getLogger(__name__)

FISCAL_DATA_BASE_URL = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service"
    "/v1/accounting/od/auctions_query"
)

# Legacy exported day estimates (kept for compatibility): (min_remaining_days, max_remaining_days, max_original_days)
# Based on CME contract specifications
ELIGIBILITY_RULES: dict[str, tuple[int, int, int]] = {
    # 2-Year: original ≤ 2y 3m, remaining 1y 9m - 2y
    "TU": (int(1.75 * 365), int(2 * 365), int(2.25 * 365)),
    "ZT": (int(1.75 * 365), int(2 * 365), int(2.25 * 365)),
    # 5-Year: original ≤ 5y 3m, remaining 4y 2m - 5y 3m
    "FV": (int(4.17 * 365), int(5.25 * 365), int(5.25 * 365)),
    "ZF": (int(4.17 * 365), int(5.25 * 365), int(5.25 * 365)),
    # 10-Year: original ≤ 10y, remaining 6y 6m - 10y
    "TY": (int(6.5 * 365), int(10 * 365), int(10 * 365)),
    "ZN": (int(6.5 * 365), int(10 * 365), int(10 * 365)),
    # Ultra 10-Year: original = 10y, remaining 9y 5m - 10y
    "TN": (int(9.42 * 365), int(10 * 365), int(10 * 365)),
}


# Calendar months (minimum remaining, maximum remaining, maximum original).
_MONTH_RULES = {
    "TU": (21, 24, 27),
    "ZT": (21, 24, 27),
    "FV": (50, 63, 63),
    "ZF": (50, 63, 63),
    "TY": (78, 120, 120),
    "ZN": (78, 120, 120),
    "TN": (113, 120, 120),
}


@dataclass(frozen=True)
class TreasuryNote:
    """Treasury note/bond data from Fiscal Data API."""

    cusip: str
    coupon_rate: float
    issue_date: date
    maturity_date: date
    auction_date: date
    security_term: str


def _parse_date(date_str: str | None) -> date | None:
    """Parse date from API response."""
    if not isinstance(date_str, str) or not date_str:
        return None
    try:
        return datetime.fromisoformat(date_str.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return datetime.strptime(date_str[:10], "%Y-%m-%d").date()
        except ValueError:
            return None


def _http_error_types() -> tuple[type[Exception], ...]:
    """Transport exceptions from httpx plus legacy requests.Session if loaded."""
    errors: list[type[Exception]] = [httpx.HTTPError, ValueError]
    requests_mod = sys.modules.get("requests")
    request_exc = getattr(requests_mod, "RequestException", None)
    if isinstance(request_exc, type) and issubclass(request_exc, Exception):
        errors.append(request_exc)
    return tuple(errors)


def _download_notes(session: Any) -> tuple[TreasuryNote, ...]:
    notes = []
    page = 1
    seen: set[str] = set()
    total = None
    http_errors = _http_error_types()
    while total is None or len(seen) < total:
        params: dict[str, str | int] = {
            "filter": "security_type:eq:Note",
            "fields": "cusip,security_term,int_rate,issue_date,maturity_date,auction_date,original_security_term",
            "sort": "-auction_date",
            "page[size]": 500,
            "page[number]": page,
        }
        try:
            response = session.get(FISCAL_DATA_BASE_URL, params=params, timeout=60)
            response.raise_for_status()
            payload = response.json()
        except http_errors as exc:
            raise DataRetrievalError(f"Treasury page {page} failed: {exc}") from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("meta"), dict):
            raise DataRetrievalError(f"Malformed Treasury response on page {page}")
        count = payload["meta"].get("total-count")
        if isinstance(count, str) and count.isdecimal():
            count = int(count)
        if (
            type(count) is not int
            or count < 0
            or (total is not None and total != count)
        ):
            raise DataRetrievalError(f"Invalid Treasury total-count on page {page}")
        total = count
        data = payload.get("data")
        if (
            not isinstance(data, list)
            or (not data and len(seen) < total)
            or len(seen) + len(data) > total
        ):
            raise DataRetrievalError(f"Inconsistent Treasury data on page {page}")

        for row in data:
            if not isinstance(row, dict):
                raise DataRetrievalError(f"Malformed Treasury row on page {page}")
            # Count each raw record once, including unusable auctions. Distinct
            # reopenings of the same CUSIP must still advance pagination.
            identity = json.dumps(row, sort_keys=True)
            if identity in seen:
                raise DataRetrievalError(f"Repeated Treasury record on page {page}")
            seen.add(identity)
            issue = _parse_date(row.get("issue_date"))
            maturity = _parse_date(row.get("maturity_date"))
            auction = _parse_date(row.get("auction_date"))
            cusip = row.get("cusip")
            if not issue or not maturity or not auction or not cusip:
                continue
            try:
                coupon = float(row["int_rate"])
            except (KeyError, ValueError, TypeError):
                continue
            notes.append(
                TreasuryNote(
                    cusip=cusip,
                    coupon_rate=coupon,
                    issue_date=issue,
                    maturity_date=maturity,
                    auction_date=auction,
                    security_term=row.get("original_security_term")
                    or row.get("security_term")
                    or "",
                )
            )
        page += 1
    return tuple(notes)


@lru_cache(maxsize=1)
def _cached_notes() -> tuple[TreasuryNote, ...]:
    with httpx.Client(follow_redirects=True) as session:
        return _download_notes(session)


def fetch_all_notes(session: Any = None) -> list[TreasuryNote]:
    """Copy the complete cached result, or fetch fresh using a caller-owned session."""
    return list(_cached_notes() if session is None else _download_notes(session))


fetch_all_notes.cache_clear = _cached_notes.cache_clear  # type: ignore[attr-defined]


def get_deliverable_basket(
    futures_root: str,
    first_delivery_date: date,
    notes: list[TreasuryNote] | None = None,
) -> list[TreasuryNote]:
    """
    Get deliverable basket for a futures contract.

    Reconstructs the basket by applying CME eligibility rules to all
    Treasury notes that were issued before the delivery date.

    Args:
        futures_root: Futures root ('TY', 'FV', 'TU', etc.)
        first_delivery_date: First delivery date of the contract
        notes: Pre-fetched notes, or None to fetch from API

    Returns:
        List of eligible TreasuryNote objects
    """
    if futures_root not in _MONTH_RULES:
        logger.error(f"Unknown futures root: {futures_root}")
        return []
    if notes is None:
        notes = fetch_all_notes()

    min_remaining, max_remaining, max_original = _MONTH_RULES[futures_root]
    earliest = first_delivery_date + relativedelta(months=min_remaining)
    latest = first_delivery_date + relativedelta(months=max_remaining)
    original_issues: dict[str, TreasuryNote] = {}
    for note in notes:
        existing = original_issues.get(note.cusip)
        if existing is None or note.issue_date < existing.issue_date:
            original_issues[note.cusip] = note

    eligible = []
    for note in original_issues.values():
        if (
            note.issue_date >= first_delivery_date
            or not earliest <= note.maturity_date <= latest
        ):
            continue
        original_limit = note.issue_date + relativedelta(months=max_original)
        if note.maturity_date > original_limit:
            continue
        if futures_root == "TN" and note.maturity_date != original_limit:
            continue
        eligible.append(note)

    # Sort by maturity (longest first - typically higher duration)
    eligible.sort(key=lambda n: n.maturity_date, reverse=True)

    logger.info(
        f"Found {len(eligible)} deliverable notes for {futures_root} "
        f"at {first_delivery_date}"
    )
    return eligible
