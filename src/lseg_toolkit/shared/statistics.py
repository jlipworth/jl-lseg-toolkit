"""
Summary statistics utilities for pipeline reports.

These functions use standard pandas operations (mean, median, nunique, groupby)
and provide a common interface for calculating report statistics.
"""

from typing import Any

import pandas as pd


def normalize_sector_series(
    series: pd.Series, default: str | None = "Unknown"
) -> pd.Series:
    """Trim sector names and group missing labels, optionally retaining nulls."""
    sectors = series.astype("string").str.strip().fillna("")
    return sectors.mask(sectors.str.lower().isin(["", "nan"]), default)


def calculate_summary_statistics(
    df: pd.DataFrame,
    sector_col: str | None = None,
    market_cap_col: str | None = None,
    market_cap_divisor: float = 1.0,
) -> dict[str, Any]:
    """
    Calculate summary statistics for a DataFrame.

    Uses pandas built-in aggregation functions:
    - len() for count
    - Series.nunique() for unique sector count
    - Series.mean() / Series.median() for market cap stats

    Args:
        df: DataFrame to analyze
        sector_col: Column name for sector (optional)
        market_cap_col: Column name for market cap (optional)
        market_cap_divisor: Display divisor (e.g., 1_000_000 for millions)

    Returns:
        Dictionary with statistics:
        - Total Companies: int
        - Total Sectors: int (if sector_col provided)
        - Avg Market Cap (M): float (if market_cap_col provided)
        - Median Market Cap (M): float (if market_cap_col provided)
    """
    stats: dict[str, Any] = {
        "Total Companies": len(df),
    }

    if sector_col and sector_col in df.columns:
        stats["Total Sectors"] = normalize_sector_series(df[sector_col]).nunique()

    if market_cap_col and market_cap_col in df.columns:
        market_caps = df[market_cap_col].dropna()
        if len(market_caps) > 0:
            stats["Avg Market Cap (M)"] = round(
                market_caps.mean() / market_cap_divisor, 2
            )
            stats["Median Market Cap (M)"] = round(
                market_caps.median() / market_cap_divisor, 2
            )

    return stats


def calculate_sector_breakdown(
    df: pd.DataFrame,
    sector_col: str,
    market_cap_col: str | None = None,
    market_cap_divisor: float = 1.0,
) -> dict[str, dict[str, Any]]:
    """
    Calculate sector breakdown with counts, percentages, and market cap statistics.

    Args:
        df: DataFrame to analyze
        sector_col: Column name for sector grouping
        market_cap_col: Column name for market cap (optional)
        market_cap_divisor: Display divisor (e.g., 1_000_000 for millions)

    Returns:
        Dictionary mapping sector names to:
        - count: int
        - percentage: float
        - avg_market_cap: float (if market_cap_col provided)
        - median_market_cap: float (if market_cap_col provided)
    """
    if sector_col not in df.columns or len(df) == 0:
        return {}

    total = len(df)
    sectors = normalize_sector_series(df[sector_col])
    has_caps = market_cap_col is not None and market_cap_col in df.columns
    if has_caps:
        caps = df[market_cap_col] / market_cap_divisor
        grouped = (
            caps.groupby(sectors, sort=False).agg(["size", "mean", "median"]).round(2)
        )
    else:
        grouped = sectors.groupby(sectors, sort=False).agg(["size"])
    breakdown: dict[str, dict[str, Any]] = {}
    ordered = grouped.sort_values("size", ascending=False, kind="stable")
    for sector, size, *metrics in ordered.itertuples(name=None):
        count = int(size)
        entry: dict[str, Any] = {"count": count, "percentage": count / total * 100}
        if metrics and pd.notna(metrics[0]):
            entry["avg_market_cap"], entry["median_market_cap"] = metrics
        breakdown[str(sector)] = entry
    return breakdown
