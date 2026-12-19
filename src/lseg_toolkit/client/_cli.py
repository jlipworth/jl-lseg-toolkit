"""Common command-line options and error handling for equity reports."""

import argparse
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager

from ..exceptions import ConfigurationError, LsegError
from .constituents import get_available_indices


def add_report_options(
    parser: argparse.ArgumentParser, *, screener: bool = False
) -> None:
    parser.add_argument(
        "--list-indices", action="store_true", help="List available indices and exit"
    )
    parser.add_argument(
        "--index",
        *(["-i"] if screener else []),
        default="SPX",
        help="Index code (default: SPX)",
    )
    for bound, label in (("min", "Minimum"), ("max", "Maximum")):
        parser.add_argument(
            f"--{bound}-cap",
            *([f"--{bound}"] if screener else []),
            dest=f"{bound}_mkt_cap" if screener else f"{bound}_cap",
            type=float,
            help=f"{label} market cap in millions (default: no restriction)",
        )
    parser.add_argument(
        "--output-dir", default="exports", help="Output directory (default: exports)"
    )


def list_indices(command: str = "lseg-earnings") -> None:
    indices = get_available_indices()
    print("Available Indices")
    for code, info in sorted(
        indices.items(), key=lambda item: (item[1]["region"], item[0])
    ):
        print(
            f"  {code:12} - {info['name']:30} ({info['region']}) {info['description']}"
        )
    print(f"Total: {len(indices)} indices")
    print(f"Usage: {command} --index SPX")


@contextmanager
def report_errors(action: str) -> Iterator[None]:
    try:
        yield
    except ConfigurationError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
    except LsegError as exc:
        print(f"Error: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        print(f"{action} interrupted by user", file=sys.stderr)
        sys.exit(130)
    except Exception:
        traceback.print_exc()
    else:
        return
    sys.exit(1)
