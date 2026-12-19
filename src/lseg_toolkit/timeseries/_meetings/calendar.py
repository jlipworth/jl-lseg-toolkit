"""Shared English month names and central-bank website transport."""

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from html import unescape

import httpx

from lseg_toolkit.exceptions import DataRetrievalError

_MONTH_NAMES = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]
MONTH_PATTERN = "|".join(_MONTH_NAMES)
MONTH_ABBR = [month[:3] for month in _MONTH_NAMES]
MONTHS = {month.lower(): i for i, month in enumerate(_MONTH_NAMES, 1)}
MONTHS.update({month.lower(): i for i, month in enumerate(MONTH_ABBR, 1)})
MONTHS["sept"] = 9

_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def calendar_text(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


@contextmanager
def calendar_client(
    *,
    timeout: float = 30.0,
    client_factory: Callable[..., httpx.Client] | None = None,
) -> Iterator[httpx.Client]:
    """Reuse one connection pool across a central bank's listing pages."""
    if client_factory is None:
        client_factory = httpx.Client
    try:
        with client_factory(
            timeout=timeout, follow_redirects=True, headers={"User-Agent": _BROWSER_UA}
        ) as client:
            yield client
    except httpx.HTTPError:
        raise DataRetrievalError("Failed to fetch central-bank page") from None


def fetch_html(
    url: str,
    *,
    params: dict[str, str] | None = None,
    timeout: float = 30.0,
    client_factory: Callable[..., httpx.Client] | None = None,
) -> str:
    with calendar_client(timeout=timeout, client_factory=client_factory) as client:
        response = client.get(url, params=params)
        response.raise_for_status()
        return response.text
