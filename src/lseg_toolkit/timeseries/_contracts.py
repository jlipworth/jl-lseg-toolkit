"""Shared delivery-month parsing and formatting for futures RICs."""

import re
from datetime import date

from .constants import FUTURES_MONTH_CODES, FUTURES_MONTH_TO_INT

CONTINUOUS_RIC_PATTERN = re.compile(r"^[A-Za-z0-9]+c[1-9]\d*$")
DELIVERY_PATTERN = re.compile(rf".+?([{FUTURES_MONTH_CODES}])(\d{{1,2}})(?:\^(\d))?")


def delivery_month(
    ric: str, reference_year: int | None = None
) -> tuple[int, int] | None:
    """Resolve short years around the observations, allowing 20 years forward."""
    match = DELIVERY_PATTERN.fullmatch(ric)
    if not match:
        return None
    code, digits, decade = match.groups()
    reference = reference_year or date.today().year
    if len(digits) == 1 and decade is not None:
        digits = decade + digits
    modulus, horizon = (100, 20) if len(digits) == 2 else (10, 5)
    latest = reference + horizon
    year = latest - (latest - int(digits)) % modulus
    return year, FUTURES_MONTH_TO_INT[code]


def month_code(year: int, month: int) -> tuple[str, str]:
    return FUTURES_MONTH_CODES[month - 1], f"{year % 100:02d}"


def delivery_ric(root: str, year: int, month: int) -> str:
    code, suffix = month_code(year, month)
    return f"{root}{code}{suffix}"


def validate_ff_rank(rank: int) -> int:
    """Fed Funds continuous symbols encode one or two digits, starting at 1."""
    if type(rank) is not int or not 1 <= rank <= 99:
        raise ValueError(f"rank must be between 1 and 99, got {rank}")
    return rank
