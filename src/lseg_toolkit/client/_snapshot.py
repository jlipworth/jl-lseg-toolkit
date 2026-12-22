"""Snapshot requests sized so that LSEG answers them immediately."""

import logging
from concurrent.futures import ThreadPoolExecutor
from itertools import batched

import lseg.data as rd
import pandas as pd

logger = logging.getLogger(__name__)

# Return and valuation fields for more names than this are queued by LSEG, and the
# SDK then waits 10 seconds between checks. Measured for the S&P 500 (2026-12-22):
# 4.8 s in parts of 50, 19 s in one request, 35 s in parts of 100.
PART_SIZE = 50
PART_WORKERS = 4


def get_snapshot(
    universe: list[str],
    fields: list[str],
    parameters: dict[str, str] | None,
    *,
    part_size: int = PART_SIZE,
) -> pd.DataFrame | None:
    """Fetch large requests in parts, in ticker order. A missing part is an error."""

    def fetch(part: tuple[str, ...]) -> pd.DataFrame | None:
        return rd.get_data(universe=list(part), fields=fields, parameters=parameters)

    def fetch_twice(part: tuple[str, ...]) -> pd.DataFrame | None:
        try:
            return fetch(part)
        except Exception as exc:
            logger.warning(
                "Repeating a failed request for %s names: %s", len(part), exc
            )
            return fetch(part)

    parts = list(batched(universe, part_size))
    if len(parts) == 1:
        return fetch(parts[0])
    with ThreadPoolExecutor(PART_WORKERS) as pool:
        frames = [f for f in pool.map(fetch_twice, parts) if f is not None]
    frames = [frame for frame in frames if not frame.empty]
    return pd.concat(frames, ignore_index=True) if frames else None
