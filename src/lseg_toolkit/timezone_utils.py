"""
Timezone utilities for LSEG data.

IMPORTANT: LSEG returns all earnings times in GMT/UTC.
This module provides conversion from GMT to user's desired timezone.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd


def convert_datetime_to_timezone(
    dt: datetime, from_tz: str = "GMT", to_tz: str = "US/Eastern"
) -> datetime:
    """
    Convert a datetime from one timezone to another.

    LSEG returns all times in GMT/UTC, so from_tz defaults to 'GMT'.

    Args:
        dt: Datetime object (naive or aware)
        from_tz: Source timezone string (default: 'GMT')
        to_tz: Target timezone string (e.g., 'US/Eastern')

    Returns:
        Datetime object in target timezone

    Examples:
        >>> dt = datetime(2025, 10, 30, 20, 0, 0)  # 8:00 PM GMT
        >>> convert_datetime_to_timezone(dt, 'GMT', 'US/Eastern')
        # Returns 2025-10-30 16:00:00 EDT (4:00 PM Eastern)
    """
    source_tz = ZoneInfo(from_tz)
    target_tz = ZoneInfo(to_tz)

    if dt.tzinfo is None:
        first = dt.replace(tzinfo=source_tz, fold=0)
        second = dt.replace(tzinfo=source_tz, fold=1)
        # Match pytz.localize() default (is_dst=False) for ambiguous fall-back times.
        aware = (
            second
            if first.utcoffset() != second.utcoffset() and second.dst() == timedelta(0)
            else first
        )
    else:
        aware = dt
    return aware.astimezone(target_tz)


def add_timezone_converted_columns(
    df: pd.DataFrame,
    target_tz: str = "US/Eastern",
    datetime_col: str = "Event Start Date Time",
) -> pd.DataFrame:
    """
    Add timezone-converted datetime columns to earnings DataFrame.

    Convert the GMT/UTC timestamps supplied by LSEG to the target timezone.

    Args:
        df: DataFrame with earnings data
        target_tz: Target timezone to convert to (default: US/Eastern)
        datetime_col: Name of datetime column to convert

    Returns:
        DataFrame with added columns:
            - Event Start Date Time (GMT): Original GMT time with timezone info
            - Event Start Date Time ({target_tz}): Converted time
            - Event Time ({target_tz}): 12-hour time, missing for date-only entries
            - Event Time Display: 24-hour time, blank for date-only entries
            - Event Local Date: Calendar date in the target timezone

    Examples:
        >>> df = get_earnings_data(['AAPL.O', 'BP.L'])
        >>> df = add_timezone_converted_columns(df, 'US/Eastern')
        # Now has converted times in US/Eastern
    """
    if df is None or df.empty:
        return df

    if datetime_col not in df.columns:
        return df

    tz = ZoneInfo(target_tz)
    result = df.copy()
    utc = pd.to_datetime(df[datetime_col], utc=True, format="mixed", errors="coerce")
    # An exact UTC midnight is a date with no announced time. Keep its
    # calendar day in the local zone, even west of Greenwich.
    date_only = utc.eq(utc.dt.normalize())
    local = utc.dt.tz_convert(tz)
    if date_only.any():
        local = local.copy()
        local.loc[date_only] = (
            utc.loc[date_only]
            .dt.tz_localize(None)
            .dt.tz_localize(tz, ambiguous=False, nonexistent="shift_forward")
        )
    result[f"{datetime_col} (GMT)"] = utc.dt.tz_convert(ZoneInfo("GMT"))
    result[f"{datetime_col} ({target_tz})"] = local
    announced = local.mask(date_only)
    result[f"Event Time ({target_tz})"] = announced.dt.strftime("%I:%M %p %Z")
    result["Event Time Display"] = announced.dt.strftime("%H:%M %Z").fillna("")
    result["Event Local Date"] = local.dt.date
    return result


convert_earnings_times = add_timezone_converted_columns
