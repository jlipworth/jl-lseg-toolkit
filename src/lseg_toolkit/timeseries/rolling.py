"""
Continuous contract rolling logic.

Provides functions to build continuous futures contracts from
discrete contracts using various roll methods and adjustments.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any, cast

import pandas as pd

from lseg_toolkit.exceptions import RollCalculationError
from lseg_toolkit.timeseries._contracts import delivery_month
from lseg_toolkit.timeseries.enums import ContinuousType, RollMethod
from lseg_toolkit.timeseries.models import RollEvent

logger = logging.getLogger(__name__)


# =============================================================================
# Main Entry Point
# =============================================================================


def label_continuous_data(
    df: pd.DataFrame,
    get_contract: Callable[[date], str],
    date_col: str = "session_date",
) -> pd.DataFrame:
    """
    Label continuous-contract rows with the corresponding discrete contract.

    Args:
        df: Continuous-contract DataFrame.
        get_contract: Callable that maps a date to a contract code.
        date_col: Preferred column containing the labeling date. If absent,
            the DataFrame index is used.

    Returns:
        Copy of ``df`` with a ``source_contract`` column added.
    """
    if df.empty:
        return df.copy()

    result = df.copy()
    dates = pd.DatetimeIndex(
        pd.to_datetime(result.get(date_col, result.index))
    ).normalize()
    labels = {day: get_contract(day.date()) for day in dates.unique()}
    result["source_contract"] = dates.map(labels)
    return result


def _ordered_contracts(contracts_data: dict[str, pd.DataFrame]) -> list[str]:
    """Order contracts by delivery month, never by the lexical RIC spelling.

    One-digit live RIC years are resolved against the last observation year;
    expired RIC decade suffixes take precedence when supplied.
    """

    def key(ric: str) -> tuple[int, int, str]:
        df = contracts_data[ric]
        last = pd.Timestamp(df.index.max()) if not df.empty else None
        delivery = delivery_month(ric, last.year if last is not None else None)
        if delivery is not None:
            return *delivery, ric
        return (last.year, last.month, ric) if last is not None else (9999, 12, ric)

    return sorted(contracts_data, key=key)


def build_continuous(
    contracts_data: dict[str, pd.DataFrame],
    roll_method: RollMethod = RollMethod.VOLUME_SWITCH,
    continuous_type: ContinuousType = ContinuousType.RATIO_ADJUSTED,
    roll_days_before: int = 5,
) -> tuple[pd.DataFrame, list[RollEvent]]:
    """
    Build continuous contract from discrete contract data.

    Args:
        contracts_data: Dict mapping contract RIC to OHLCV DataFrame.
            DataFrames must have DatetimeIndex and columns:
            open, high, low, close, volume, open_interest.
        roll_method: Method for determining roll dates.
        continuous_type: Type of adjustment to apply.
        roll_days_before: Days before expiry for FIXED_DAYS method.

    Returns:
        Tuple of (continuous DataFrame, list of RollEvent objects).

    Raises:
        RollCalculationError: If roll calculation fails.
    """
    prepared = {}
    for ric, frame in contracts_data.items():
        if frame.empty:
            continue
        index = pd.DatetimeIndex(pd.to_datetime(frame.index))
        if index.hasnans or not index.is_unique or not index.equals(index.normalize()):
            raise RollCalculationError(
                "Custom rolling requires unique daily observations; "
                "intraday bars are unsupported"
            )
        frame = frame.set_axis(index)
        prepared[ric] = frame if index.is_monotonic_increasing else frame.sort_index()
    if not prepared:
        raise RollCalculationError("No contract data provided")
    contracts_data = prepared

    # Detect roll dates based on method
    if roll_method == RollMethod.VOLUME_SWITCH:
        roll_dates = _detect_roll_dates_volume(contracts_data)
    elif roll_method == RollMethod.FIRST_NOTICE:
        roll_dates = _detect_roll_dates_first_notice(contracts_data)
    elif roll_method == RollMethod.FIXED_DAYS:
        roll_dates = _detect_roll_dates_fixed(contracts_data, roll_days_before)
    elif roll_method == RollMethod.EXPIRY:
        roll_dates = _detect_roll_dates_expiry(contracts_data)
    else:
        raise RollCalculationError(f"Unknown roll method: {roll_method}")

    if any(a[0] >= b[0] for a, b in zip(roll_dates, roll_dates[1:], strict=False)):
        raise RollCalculationError("Roll dates must increase with contract expiry")

    ordered = _ordered_contracts(contracts_data)
    expected_edges = list(zip(ordered, ordered[1:], strict=False))
    if [(front, back) for _, front, back in roll_dates] != expected_edges[
        : len(roll_dates)
    ]:
        raise RollCalculationError(
            "Disconnected roll chain; cannot skip a contract transition"
        )

    # Build roll events
    roll_events = _build_roll_events(contracts_data, roll_dates, roll_method.value)

    if [
        (event.roll_date, event.from_contract, event.to_contract)
        for event in roll_events
    ] != roll_dates:
        raise RollCalculationError(
            "Roll events do not match detected consecutive transitions"
        )

    return _stitch(contracts_data, ordered, roll_events, continuous_type), roll_events


# =============================================================================
# Roll Detection Methods
# =============================================================================


def _detect_roll_dates_volume(
    contracts_data: dict[str, pd.DataFrame],
) -> list[tuple[date, str, str]]:
    """
    Detect roll dates using volume switch method.

    Roll when back month volume exceeds front month.

    Returns:
        List of (roll_date, from_contract, to_contract) tuples.
    """
    contracts = _ordered_contracts(contracts_data)
    if len(contracts) < 2:
        return []

    roll_dates: list[tuple[date, str, str]] = []

    # Compare consecutive contracts
    for i in range(len(contracts) - 1):
        front = contracts[i]
        back = contracts[i + 1]

        front_df = contracts_data[front]
        back_df = contracts_data[back]

        if front_df.empty or back_df.empty:
            continue

        # Get overlapping dates
        overlap_start = max(front_df.index.min(), back_df.index.min())
        overlap_end = min(front_df.index.max(), back_df.index.max())

        if overlap_start > overlap_end:
            continue

        # Find date where back volume > front volume
        front_vol = front_df.loc[overlap_start:overlap_end, "volume"]
        back_vol = back_df.loc[overlap_start:overlap_end, "volume"]

        # Align indices
        aligned = pd.DataFrame({"front": front_vol, "back": back_vol}).dropna()

        # Find first date where back > front
        cross_mask = aligned["back"] > aligned["front"]
        cross_dates = aligned[cross_mask].index

        if len(cross_dates) > 0:
            roll_date = cross_dates[0]
            if hasattr(roll_date, "date"):
                roll_date = roll_date.date()
            roll_dates.append((roll_date, front, back))
            logger.info(f"Volume switch: {front} -> {back} on {roll_date}")

    return roll_dates


def _detect_roll_dates_first_notice(
    contracts_data: dict[str, pd.DataFrame],
) -> list[tuple[date, str, str]]:
    """
    Detect roll dates using first notice date method.

    Note: This requires expiry dates which may not be in the data.
    Falls back to volume switch if expiry dates unavailable.

    Returns:
        List of (roll_date, from_contract, to_contract) tuples.
    """
    # First notice is typically 2 business days before last trading day
    # For simplicity, we'll use volume switch as fallback
    logger.warning(
        "First notice date detection requires expiry dates. "
        "Falling back to volume switch."
    )
    return _detect_roll_dates_volume(contracts_data)


def _detect_roll_dates_fixed(
    contracts_data: dict[str, pd.DataFrame],
    days_before: int = 5,
) -> list[tuple[date, str, str]]:
    """
    Detect roll dates using fixed days before expiry.

    Args:
        contracts_data: Contract data dict.
        days_before: Days before contract end to roll.

    Returns:
        List of (roll_date, from_contract, to_contract) tuples.
    """
    contracts = _ordered_contracts(contracts_data)
    if len(contracts) < 2:
        return []

    roll_dates: list[tuple[date, str, str]] = []

    for i in range(len(contracts) - 1):
        front = contracts[i]
        back = contracts[i + 1]

        front_df = contracts_data[front]
        if front_df.empty:
            continue

        # Roll N days before the last data point for front contract
        last_date = front_df.index.max()
        if hasattr(last_date, "date"):
            last_date = last_date.date()

        roll_date = last_date - timedelta(days=days_before)

        # Ensure roll date is in the data
        front_dates = [d.date() if hasattr(d, "date") else d for d in front_df.index]
        available_dates = [d for d in front_dates if d <= roll_date]

        if available_dates:
            roll_date = max(available_dates)
            roll_dates.append((roll_date, front, back))
            logger.info(
                f"Fixed roll ({days_before}d): {front} -> {back} on {roll_date}"
            )

    return roll_dates


def _detect_roll_dates_expiry(
    contracts_data: dict[str, pd.DataFrame],
) -> list[tuple[date, str, str]]:
    """
    Detect roll dates at contract expiry.

    Returns:
        List of (roll_date, from_contract, to_contract) tuples.
    """
    contracts = _ordered_contracts(contracts_data)
    if len(contracts) < 2:
        return []

    roll_dates: list[tuple[date, str, str]] = []

    for i in range(len(contracts) - 1):
        front = contracts[i]
        back = contracts[i + 1]

        front_df = contracts_data[front]
        if front_df.empty:
            continue

        # Roll on last date of front contract
        last_date = front_df.index.max()
        if hasattr(last_date, "date"):
            last_date = last_date.date()

        roll_dates.append((last_date, front, back))
        logger.info(f"Expiry roll: {front} -> {back} on {last_date}")

    return roll_dates


# =============================================================================
# Roll Event Construction
# =============================================================================


def _build_roll_events(
    contracts_data: dict[str, pd.DataFrame],
    roll_dates: list[tuple[date, str, str]],
    roll_method: str,
) -> list[RollEvent]:
    """
    Build RollEvent objects from roll dates.

    Args:
        contracts_data: Contract data dict.
        roll_dates: List of (roll_date, from_contract, to_contract).
        roll_method: Method name for logging.

    Returns:
        List of RollEvent objects.
    """
    events: list[RollEvent] = []

    for roll_date, from_contract, to_contract in roll_dates:
        from_price = _get_price_at_date(contracts_data[from_contract], roll_date)
        to_price = _get_price_at_date(contracts_data[to_contract], roll_date)

        event = RollEvent(
            roll_date=roll_date,
            from_contract=from_contract,
            to_contract=to_contract,
            from_price=from_price,
            to_price=to_price,
            roll_method=roll_method,
        )
        events.append(event)

    return events


def _get_price_at_date(df: pd.DataFrame, target_date: date) -> float:
    """Require a finite price on the actual switch date on both legs."""
    timestamp = pd.Timestamp(target_date, tz=cast(pd.DatetimeIndex, df.index).tz)
    for field in ("close", "mid", "settle"):
        if field in df and timestamp in df.index:
            value: Any = df.at[timestamp, field]
            if pd.isna(value):
                continue
            try:
                price = float(value)
            except (TypeError, ValueError, OverflowError):
                break
            if math.isfinite(price):
                return price
            break
    raise RollCalculationError(
        f"Missing or non-finite price at roll date {target_date}"
    )


def _after_roll(index: pd.DatetimeIndex, day: date) -> int:
    # Prepared indexes are unique and the event already verified both prices.
    return cast(int, index.get_loc(pd.Timestamp(day, tz=index.tz))) + 1


def _stitch(
    data: dict[str, pd.DataFrame],
    ordered: list[str],
    events: list[RollEvent],
    kind: ContinuousType,
) -> pd.DataFrame:
    """Walk backwards, including the roll day in the outgoing segment."""
    difference = kind == ContinuousType.DIFFERENCE_ADJUSTED
    ratio = kind == ContinuousType.RATIO_ADJUSTED
    factor = 0.0 if difference else 1.0
    segments = []
    for i in range(len(events), -1, -1):
        ric = ordered[i]
        frame = data[ric]
        index = cast(pd.DatetimeIndex, frame.index)
        start, stop = 0, len(frame)
        if i < len(events):
            event = events[i]
            stop = _after_roll(index, event.roll_date)
            if ratio:
                if not event.from_price or not event.to_price:
                    raise RollCalculationError(
                        "Ratio adjustment requires non-zero roll prices"
                    )
                factor *= event.adjustment_factor
            elif difference:
                factor += event.price_gap
            if not math.isfinite(factor) or (ratio and not factor):
                raise RollCalculationError("Invalid cumulative adjustment factor")
        if i:
            start = _after_roll(index, events[i - 1].roll_date)

        segment = frame.iloc[start:stop].copy()
        segment["source_contract"] = ric
        segment["adjustment_factor"] = factor
        for col in ("open", "high", "low", "close", "settle", "mid"):
            if col in segment and i < len(events):
                if ratio:
                    segment[col] = segment[col] * factor
                elif difference:
                    segment[col] = segment[col] + factor
        segments.append(segment)
    return pd.concat(reversed(segments))


def get_roll_calendar(
    roll_events: list[RollEvent],
) -> pd.DataFrame:
    """
    Convert roll events to a DataFrame for analysis.

    Args:
        roll_events: List of RollEvent objects.

    Returns:
        DataFrame with roll calendar data.
    """
    if not roll_events:
        return pd.DataFrame()

    records = [event.to_dict() for event in roll_events]
    df = pd.DataFrame(records)
    df["roll_date"] = pd.to_datetime(df["roll_date"])
    df.set_index("roll_date", inplace=True)
    return df
