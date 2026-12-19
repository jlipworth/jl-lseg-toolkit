"""Common lifetime management and timing for equity reports."""

from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from time import perf_counter

from ..client import LsegEquityClient


class ReportPipeline[Config](ABC):
    def __init__(self, config: Config, client: LsegEquityClient | None = None):
        self.config = config
        self._owns_client = client is None
        self.client = LsegEquityClient(auto_open=False) if client is None else client

    def run(self) -> Path:
        """Open and close only sessions created by this pipeline."""
        with self.client if self._owns_client else nullcontext():
            return self._run()

    @abstractmethod
    def _run(self) -> Path:
        """Generate and export the report."""


@contextmanager
def timer(description: str, verbose: bool = True) -> Iterator[None]:
    """Report elapsed time for a completed step."""
    start = perf_counter()
    yield
    if verbose:
        print(f"  {description}: {perf_counter() - start:.2f}s")
