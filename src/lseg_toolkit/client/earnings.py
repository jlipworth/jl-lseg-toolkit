"""
Earnings data retrieval.

Handles fetching earnings release dates, times, and return calculations.
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import lseg.data as rd
import pandas as pd

from ..constants import EARNINGS_LOOKBACK_DAYS, MAX_WORKERS
from ..exceptions import DataRetrievalError
from ._calculations import numeric
from ._snapshot import get_snapshot
from .company import snapshot_parameters

logger = logging.getLogger(__name__)

# LSEG trims a long event list without saying so. Asking for all event types lost
# most releases of an index, so request releases only and limit the names per call.
RELEASE_EVENTS = {"EventType": "RES"}
EVENT_PART_SIZE = 200

# Instruments times dates in one price request. LSEG queues larger ones. Measured for
# 503 names on 47 dates (2026-12-22): 2.5 s at 250, 19 s at 500, 10 s per single date.
MAX_PRICE_CELLS = 250


RETURN_COLUMNS = [
    "Instrument",
    "Last Earnings Date",
    "Price at Last Earnings",
    "Since Last Earnings Return",
]


def _releases(df: pd.DataFrame) -> pd.DataFrame:
    for col in ("Company Event Type", "Event Type"):
        if col in df:
            return df.loc[df[col].eq("EarningsReleases")]
    return df


def get_earnings_data(
    tickers: list[str],
    start_date: str | None = None,
    end_date: str | None = None,
    convert_timezone: str | None = None,
) -> pd.DataFrame:
    """
    Get earnings release dates and times for companies.

    Args:
        tickers: List of ticker symbols (RICs)
        start_date: Start date for filtering (YYYY-MM-DD format)
        end_date: End date for filtering (YYYY-MM-DD format)
        convert_timezone: Optional target timezone (e.g., 'US/Eastern').
                        If None, returns times in GMT (as returned by LSEG)

    Returns:
        DataFrame with columns:
            - Instrument: RIC ticker
            - Company Common Name: Company name
            - Event Start Date: Earnings release date
            - Event Start Time: Earnings release time (GMT/UTC)
            - Event Start Date Time: Combined date and time (GMT/UTC)
            - Event Type: Type of event (EarningsReleases)
            - Event Title: Title of the earnings release

        If convert_timezone is specified, adds additional columns:
            - Event Start Date Time (GMT): Original GMT time
            - Event Start Date Time ({timezone}): Converted time
            - Event Time ({timezone}): Time portion for display

    Note:
        LSEG returns all times in GMT/UTC.
        Empty times indicate the specific time has not been announced yet.
        Common patterns (in GMT):
            - ~12:00-13:00: US Before Market Open (BMO) - 8-9 AM ET
            - ~20:00-21:00: US After Market Close (AMC) - 4-5 PM ET
            - ~07:00-08:00: UK/Europe Before Market Open
            - ~05:00-06:00: Japan afternoon (2-3 PM JST)
    """
    columns = [
        "Instrument",
        "Company Common Name",
        "Event Start Date",
        "Event Start Time",
        "Event Start Date Time",
        "Company Event Type",
        "Event Title",
    ]
    if convert_timezone:
        columns.extend(
            [
                "Event Start Date Time (GMT)",
                f"Event Start Date Time ({convert_timezone})",
                f"Event Time ({convert_timezone})",
                "Event Time Display",
                "Event Local Date",
            ]
        )
    if not tickers:
        return pd.DataFrame(columns=list(dict.fromkeys(columns)))
    try:
        fields = [
            "TR.CommonName",
            "TR.EventStartDate",
            "TR.EventStartTime",
            "TR.EventStartDateTime",
            "TR.EventType",
            "TR.EventTitle",
        ]

        # Add date filtering parameters if provided
        parameters = dict(RELEASE_EVENTS)
        if start_date:
            parameters["SDate"] = start_date
        if end_date:
            parameters["EDate"] = end_date

        df = get_snapshot(tickers, fields, parameters, part_size=EVENT_PART_SIZE)

        if df is not None:
            df = _releases(df)
        if df is None or df.empty:
            return pd.DataFrame(columns=list(dict.fromkeys(columns)))

        # Convert timezone if requested
        if convert_timezone:
            from lseg_toolkit.timezone_utils import add_timezone_converted_columns

            df = add_timezone_converted_columns(df, target_tz=convert_timezone)

        return df

    except Exception as e:
        raise DataRetrievalError(f"Failed to get earnings data: {e}") from e


def _latest_releases(tickers: list[str], reference: date) -> pd.Series:
    """Find each instrument's latest release within the inclusive lookback."""
    start = reference - timedelta(days=EARNINGS_LOOKBACK_DAYS)
    events = get_snapshot(
        tickers,
        ["TR.EventStartDate", "TR.EventType"],
        {
            **RELEASE_EVENTS,
            "SDate": start.isoformat(),
            "EDate": reference.isoformat(),
        },
        part_size=EVENT_PART_SIZE,
    )
    if events is not None:
        events = _releases(events)
    if events is None or events.empty or "Event Start Date" not in events:
        return pd.Series(dtype="datetime64[ns]")
    dates = (
        pd.to_datetime(
            events["Event Start Date"], utc=True, errors="coerce", format="mixed"
        )
        .dt.tz_localize(None)
        .dt.normalize()
    )
    dates = dates.where(dates.between(pd.Timestamp(start), pd.Timestamp(reference)))
    return (
        dates.groupby(events["Instrument"], sort=False)
        .max()
        .dropna()
        .rename("Last Earnings Date")
    )


def _price_series(
    data: pd.DataFrame | pd.Series | dict[str, float] | None,
) -> pd.Series:
    """Keep the last valid close per instrument across SDK and snapshot inputs."""
    if data is None:
        return pd.Series(dtype=float)
    if isinstance(data, pd.DataFrame):
        if data.empty or "Price Close" not in data:
            return pd.Series(dtype=float)
        data = data.set_index("Instrument")["Price Close"]
    values = numeric(data if isinstance(data, pd.Series) else pd.Series(data)).dropna()
    values = values[values > 0]
    return values[~values.index.duplicated(keep="last")]


def _closing_prices(tickers: list[str], day: str | None) -> pd.Series:
    return _price_series(
        rd.get_data(
            universe=tickers,
            fields=["TR.PriceClose"],
            parameters=snapshot_parameters(day) or {},
        )
    )


def _price_batches(days: pd.Series) -> list[pd.Series]:
    """Group instruments with neighbouring dates within the request size limit."""
    batches: list[pd.Series] = []
    for _, group in days.groupby(days):
        if batches:
            merged = pd.concat([batches[-1], group])
            if len(merged) * merged.nunique() <= MAX_PRICE_CELLS:
                batches[-1] = merged
                continue
        batches.append(group)
    return batches


def _closes_on(days: pd.Series) -> pd.Series:
    """Fetch each instrument's close on its own date in one request.

    Every requested date returns a column named Price Close, in request order.
    """
    dates = sorted(days.unique())
    data = rd.get_data(
        universe=days.index.tolist(),
        fields=[f"TR.PriceClose(SDate={d},EDate={d})" for d in dates],
    )
    if data is None or data.shape[1] != len(dates) + 1:
        raise DataRetrievalError("Unexpected price columns")
    closes = [
        _price_series(data.iloc[:, [0, position]]).reindex(days.index[days == day])
        for position, day in enumerate(dates, 1)
    ]
    return pd.concat(closes)


def _return_prices(
    latest: pd.Series, as_of_date: str | None, current: pd.Series | None
) -> tuple[pd.Series, pd.Series]:
    """Fetch the historical closes alongside any snapshot request."""
    # A release on the snapshot date uses the same close for both legs.
    same_day = (
        latest.eq(pd.Timestamp(as_of_date))
        if as_of_date
        else pd.Series(False, index=latest.index)
    )
    batches = _price_batches(latest[~same_day].dt.strftime("%Y-%m-%d"))
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        snapshot = (
            executor.submit(_closing_prices, latest.index.tolist(), as_of_date)
            if current is None
            else None
        )
        requests = [executor.submit(_closes_on, batch) for batch in batches]
        if snapshot is not None:
            current = snapshot.result()
        assert current is not None
        current = current.reindex(latest.index)
        closes = [current[same_day]]
        for future in requests:
            try:
                closes.append(future.result())
            except Exception as exc:
                logger.warning("Historical price request failed: %s", exc)
    return current, pd.concat(closes).reindex(latest.index)


def get_since_last_earnings_return(
    tickers: list[str],
    as_of_date: str | None = None,
    *,
    reference_prices: pd.DataFrame | None = None,
    current_prices: pd.Series | dict[str, float] | None = None,
) -> pd.DataFrame:
    """Calculate percentage returns from the latest earnings close to a snapshot.

    Supply closes indexed by instrument via current_prices to skip the current
    price query. The older reference_prices DataFrame accepts Instrument and
    Price Close columns. Missing or invalid closes yield no return for that RIC.
    """
    try:
        if current_prices is not None and reference_prices is not None:
            raise ValueError("Supply only one of current_prices and reference_prices")
        supplied = current_prices if current_prices is not None else reference_prices
        current = _price_series(supplied) if supplied is not None else None
        if current is not None:
            tickers = [ric for ric in tickers if ric in current.index]
        if not tickers:
            return pd.DataFrame(columns=RETURN_COLUMNS)

        reference = (
            datetime.strptime(as_of_date, "%Y-%m-%d").date()
            if as_of_date
            else date.today()
        )
        latest = _latest_releases(tickers, reference)
        if latest.empty:
            return pd.DataFrame(columns=RETURN_COLUMNS)

        current, historical = _return_prices(latest, as_of_date, current)
        result = latest.to_frame()
        result["Price at Last Earnings"] = historical
        result["Since Last Earnings Return"] = numeric(
            (current / historical.where(historical > 0) - 1) * 100
        )
        return result.dropna().reset_index()[RETURN_COLUMNS]
    except Exception as e:
        raise DataRetrievalError(
            f"Failed to get since-last-earnings returns: {e}"
        ) from e
