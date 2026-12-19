"""Shared delivery-month parsing and formatting for futures RICs."""

import re
from datetime import date

from .constants import FUTURES_MONTH_CODES, FUTURES_MONTH_TO_INT

CONTINUOUS_RIC_PATTERN = re.compile(r"^[A-Za-z0-9]+c[1-9]\d*$")
DELIVERY_PATTERN = re.compile(
    rf"(.+?)([{FUTURES_MONTH_CODES}])(\d{{1,2}}|\d{{4}})(?:\^(\d))?"
)
_CONTRACT_SUFFIX = re.compile(
    rf"(?<=.)(?:c[1-9]\d?|[{FUTURES_MONTH_CODES}]\d{{1,2}})(?:\^\d+)?$"
)


def futures_root(symbol: str) -> str:
    """Strip one delivery or continuous suffix without consuming root characters."""
    return _CONTRACT_SUFFIX.sub("", symbol)


def delivery_month(
    ric: str, reference_year: int | None = None
) -> tuple[int, int] | None:
    """Resolve short years around the observations, allowing 20 years forward."""
    match = DELIVERY_PATTERN.fullmatch(ric)
    if not match:
        return None
    _, code, digits, decade = match.groups()
    if len(digits) == 4:
        return int(digits), FUTURES_MONTH_TO_INT[code]
    reference = reference_year or date.today().year
    if len(digits) == 1 and decade is not None:
        digits = decade + digits
    modulus, horizon = (100, 20) if len(digits) == 2 else (10, 5)
    latest = reference + horizon
    year = latest - (latest - int(digits)) % modulus
    return year, FUTURES_MONTH_TO_INT[code]


def month_code(year: int, month: int) -> tuple[str, str]:
    return FUTURES_MONTH_CODES[month - 1], f"{year % 100:02d}"


def delivery_ric(root: str, year: int, month: int, *, as_of: date | None = None) -> str:
    """Append the archive suffix only for delivery months before an explicit as-of date."""
    code, suffix = month_code(year, month)
    ric = f"{root}{code}{suffix}"
    if as_of is not None and (year, month) < (as_of.year, as_of.month):
        ric += f"^{year // 10 % 10}"
    return ric


def validate_ff_rank(rank: int) -> int:
    """Fed Funds continuous symbols encode one or two digits, starting at 1."""
    if type(rank) is not int or not 1 <= rank <= 99:
        raise ValueError(f"rank must be between 1 and 99, got {rank}")
    return rank
