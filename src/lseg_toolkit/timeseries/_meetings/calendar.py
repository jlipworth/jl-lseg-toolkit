"""Shared English month names and central-bank website transport."""

import re
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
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

# The Bank of England refuses other clients. The Bank of Canada refuses this one.
_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def calendar_text(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


@contextmanager
def calendar_client(
    *,
    browser: bool = False,
    timeout: float = 30.0,
    client_factory: Callable[..., httpx.Client] | None = None,
) -> Iterator[httpx.Client]:
    """Reuse one connection pool across a central bank's listing pages."""
    if client_factory is None:
        client_factory = httpx.Client
    try:
        with client_factory(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": _BROWSER_UA} if browser else None,
        ) as client:
            yield client
    except httpx.HTTPError:
        raise DataRetrievalError("Failed to fetch central-bank page") from None


def get_pages(client: httpx.Client, urls: Iterable[str]) -> list[httpx.Response]:
    """Request several pages of one site at a time, in the order given."""
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(client.get, urls))


def fetch_html(
    url: str,
    *,
    params: dict[str, str] | None = None,
    browser: bool = False,
    timeout: float = 30.0,
    client_factory: Callable[..., httpx.Client] | None = None,
) -> str:
    with calendar_client(
        browser=browser, timeout=timeout, client_factory=client_factory
    ) as client:
        response = client.get(url, params=params)
        response.raise_for_status()
        return response.text
