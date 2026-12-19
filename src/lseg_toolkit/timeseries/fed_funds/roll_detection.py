"""
Roll detection for Fed Funds continuous contracts.

Detects roll dates by finding price discontinuities in continuous contract data
and validates them against expected roll dates (1st business day of month).
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd

from lseg_toolkit.timeseries.calendars import (
    first_trading_day_of_month,
    get_lseg_cme_session_dates,
)


@dataclass
class RollDiscontinuity:
    """A detected roll discontinuity in continuous contract data."""

    roll_date: date
    price_before: float
    price_after: float
    price_change: float
    pct_change: float
    expected_roll_date: date | None
    days_from_expected: int | None
    is_validated: bool

    @property
    def price_gap(self) -> float:
        """Alias for price_change."""
        return self.price_change


def _session_dates(df: pd.DataFrame) -> pd.Series:
    """Keep stored labels and derive missing ones using the CME 22:00 UTC cutover.

    Midnight daily timestamps retain their original trade date.
    """
    if "session_date" not in df:
        return pd.to_datetime(get_lseg_cme_session_dates(df.index))
    sessions = pd.to_datetime(df["session_date"])
    if sessions.isna().any():
        sessions = sessions.fillna(pd.to_datetime(get_lseg_cme_session_dates(df.index)))
    return sessions


def detect_roll_discontinuities(
    df: pd.DataFrame,
    price_col: str = "settle",
    threshold_pct: float = 0.0005,
    threshold_abs: float = 0.02,
) -> list[RollDiscontinuity]:
    """
    Detect roll discontinuities in continuous contract data.

    Fed Funds continuous contracts (FFc1) show price jumps when rolling
    from one month's contract to the next. This function identifies these
    jumps by looking for price changes that exceed normal daily volatility.

    Args:
        df: DataFrame with DatetimeIndex and price column.
        price_col: Name of price column to analyze.
        threshold_pct: Fractional price return, e.g. 0.0005 = 0.05% (about
            0.0475 price points for a contract priced at 95).
        threshold_abs: Price points, e.g. 0.02 = 2 bp of implied rate.
            Both thresholds must be exceeded for a discontinuity to be flagged.

    Returns:
        List of RollDiscontinuity objects for detected roll dates.

    Example:
        >>> df = client.get_history("FFc1", "2024-01-01", "2024-12-31")
        >>> discontinuities = detect_roll_discontinuities(df)
        >>> for d in discontinuities:
        ...     print(f"{d.roll_date}: {d.price_change:.4f} ({d.pct_change:.2%})")
    """
    if df.empty or price_col not in df.columns:
        return []

    changes = pd.DataFrame({"price": df[price_col], "session": _session_dates(df)})
    changes = (
        changes.dropna().sort_index(kind="stable").sort_values("session", kind="stable")
    )
    changes["before"] = changes["price"].shift()
    changes["diff"] = changes["price"].diff()
    changes["pct"] = changes["price"].pct_change(fill_method=None)
    mask = (changes["diff"].abs() >= threshold_abs) & (
        changes["pct"].abs() >= threshold_pct
    )

    discontinuities = []
    for price, session, before, change, pct in changes.loc[mask].itertuples(
        index=False, name=None
    ):
        day = session.date()
        expected = _get_expected_roll_date(day)
        delta = (day - expected).days
        discontinuities.append(
            RollDiscontinuity(
                roll_date=day,
                price_before=float(before),
                price_after=float(price),
                price_change=float(change),
                pct_change=float(pct),
                expected_roll_date=expected,
                days_from_expected=delta,
                is_validated=abs(delta) <= 3,
            )
        )
    return discontinuities


def _get_expected_roll_date(ref_date: date) -> date:
    """
    Get the expected roll date for a given month.

    Fed Funds continuous contracts roll on the 1st CME session day of each month,
    switching from the prior month contract to the current month contract.

    Args:
        ref_date: A date in the month to find the roll date for.

    Returns:
        Expected roll date (1st CME session day of the month).
    """
    return first_trading_day_of_month(ref_date.year, ref_date.month, "CME")


def get_expected_roll_dates(
    start: date,
    end: date,
) -> list[date]:
    """
    Generate expected roll dates for Fed Funds in a date range.

    Args:
        start: Start date.
        end: End date.

    Returns:
        List of expected roll dates (1st CME session day of each month).

    Example:
        >>> get_expected_roll_dates(date(2024, 1, 1), date(2024, 2, 29))
        [datetime.date(2024, 1, 2), datetime.date(2024, 2, 1)]
    """
    roll_dates: list[date] = []

    # Start from first of start month
    current = date(start.year, start.month, 1)

    while current <= end:
        roll_date = _get_expected_roll_date(current)
        if start <= roll_date <= end:
            roll_dates.append(roll_date)

        # Move to next month
        if current.month == 12:
            current = date(current.year + 1, 1, 1)
        else:
            current = date(current.year, current.month + 1, 1)

    return roll_dates


def compare_roll_dates(
    detected: list[RollDiscontinuity],
    expected: list[date],
    tolerance_days: int = 3,
) -> dict:
    """
    Compare detected roll discontinuities against expected roll dates.

    Args:
        detected: List of detected discontinuities.
        expected: List of expected roll dates.
        tolerance_days: Maximum days difference to consider a match.

    Returns:
        Dict with comparison results:
        - matched: List of (expected_date, detected_disc) tuples
        - missed: Expected dates with no detected discontinuity
        - unexpected: Detected discontinuities not near expected dates
    """
    observations = sorted(detected, key=lambda disc: disc.roll_date)
    days = [disc.roll_date for disc in observations]
    expected = sorted(expected)
    tolerance = timedelta(days=tolerance_days)
    candidates: list[tuple[int, int, int]] = []
    for i, day in enumerate(expected):
        left = bisect_left(days, day - tolerance)
        right = bisect_right(days, day + tolerance)
        candidates.extend((abs((days[j] - day).days), i, j) for j in range(left, right))

    # Prefer the closest pair, breaking ties chronologically. Track positions
    # so separate observations on the same session retain their identities.
    pairs: dict[int, int] = {}
    used: set[int] = set()
    for _, i, j in sorted(candidates):
        if i not in pairs and j not in used:
            pairs[i] = j
            used.add(j)
    matched = [(expected[i], observations[pairs[i]]) for i in sorted(pairs)]
    missed = [day for i, day in enumerate(expected) if i not in pairs]
    unexpected = [disc for j, disc in enumerate(observations) if j not in used]

    return {
        "matched": matched,
        "missed": missed,
        "unexpected": unexpected,
        "match_rate": len(matched) / len(expected) if expected else 0.0,
    }


def validate_roll_assumptions(
    df: pd.DataFrame,
    price_col: str = "settle",
) -> dict:
    """
    Validate the assumption that FF rolls on 1st business day of month.

    Args:
        df: Continuous contract data with DatetimeIndex.
        price_col: Price column name.

    Returns:
        Dict with validation results including match rate and details.

    Example:
        >>> df = client.get_history("FFc1", "2020-01-01", "2024-12-31")
        >>> results = validate_roll_assumptions(df)
        >>> print(f"Match rate: {results['match_rate']:.1%}")
    """
    if df.empty:
        return {"error": "Empty DataFrame", "match_rate": 0.0}

    sessions = _session_dates(df)
    start, end = sessions.min().date(), sessions.max().date()

    # Detect discontinuities
    detected = detect_roll_discontinuities(df.assign(session_date=sessions), price_col)

    # Get expected roll dates
    expected = get_expected_roll_dates(start, end)

    # Compare
    comparison = compare_roll_dates(detected, expected)

    return {
        "start_date": start,
        "end_date": end,
        "expected_rolls": len(expected),
        "detected_discontinuities": len(detected),
        "matched": len(comparison["matched"]),
        "missed": len(comparison["missed"]),
        "unexpected": len(comparison["unexpected"]),
        "match_rate": comparison["match_rate"],
        "details": comparison,
    }
