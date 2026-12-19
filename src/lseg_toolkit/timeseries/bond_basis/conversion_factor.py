"""
CME Treasury Futures Conversion Factor utilities.

Provides:
1. Lookup from CME's official Excel tables (preferred)
2. CF calculation using CME's formula (fallback)
3. Parsing of CME Excel/CSV conversion factor files
4. Storage of CFs in the database

Note: CME publishes CFs at:
- https://www.cmegroup.com/trading/interest-rates/us-treasury-futures-conversion-factor-lookup-tables.html
- Excel file stored in: imports/treasury-futures-conversion-factor-look-up-tables.xls
"""

from __future__ import annotations

import csv
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from math import isfinite
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

import pandas as pd

from .extractor import get_first_delivery_date

if TYPE_CHECKING:
    from typing import Any

    import psycopg

# Default path to CME CF lookup table
DEFAULT_CF_FILE = (
    Path(__file__).parents[4]
    / "imports"
    / "treasury-futures-conversion-factor-look-up-tables.xls"
)

# Sheet names in CME Excel file
CME_SHEET_NAMES = {
    "TU": "2-Year Note Table",
    "ZT": "2-Year Note Table",
    "Z3N": "3-Year Note Table",
    "3YR": "3-Year Note Table",
    "FV": "5-Year Note Table",
    "ZF": "5-Year Note Table",
    "TN": "10-Year Note Table",
    "TY": "10-Year Note Table",
    "ZN": "10-Year Note Table",
    "US": "Classic Bond & Ultra Bond Table",
    "ZB": "Classic Bond & Ultra Bond Table",
    "UL": "Classic Bond & Ultra Bond Table",
    "UB": "Classic Bond & Ultra Bond Table",
}


CFTable = Mapping[float, Mapping[str, float]]
_MONTHLY = {"TU", "ZT", "Z3N", "3YR", "FV", "ZF"}


def _rounded_months(root: str, maturity: date, delivery: date) -> int:
    if root not in CME_SHEET_NAMES:
        raise ValueError(f"Unsupported futures root: {root}")
    months = months_to_maturity(maturity, delivery)
    return months if root in _MONTHLY else months - months % 3


@dataclass
class ConversionFactorResult:
    """Result of a conversion factor calculation or lookup."""

    bond_cusip: str
    futures_contract: str
    conversion_factor: float
    source: str  # calculated, cme_lookup, cme_excel, cme_csv
    coupon_rate: float
    maturity_date: date
    first_delivery_date: date


def load_cme_cf_table(
    filepath: str | Path | None = None,
    sheet_name: str = "10-Year Note Table",
) -> CFTable:
    """
    Load CME conversion factor lookup table from Excel file.

    Args:
        filepath: Path to CME Excel file. Defaults to imports/ directory.
        sheet_name: Sheet to load (e.g., '10-Year Note Table').

    Returns:
        Read-only mapping: {coupon: {years_months: cf}}
        Example: {4.125: {'6—6': 0.9003, '7—0': 0.8941, ...}}
    """
    path = (Path(filepath) if filepath else DEFAULT_CF_FILE).resolve()
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {}
    return _read_table(path, sheet_name, stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=16)
def _read_table(path: Path, sheet_name: str, _mtime_ns: int, _size: int) -> CFTable:
    df = pd.read_excel(path, sheet_name=sheet_name, header=None)
    headers = df.iloc[4, 1:].tolist()
    table = {}
    for coupon, *values in df.iloc[5:].itertuples(index=False, name=None):
        if pd.notna(coupon):
            table[float(coupon)] = MappingProxyType(
                {
                    str(key): float(value)
                    for key, value in zip(headers, values, strict=True)
                    if pd.notna(key) and pd.notna(value)
                }
            )
    return MappingProxyType(table)


def lookup_cf_from_table(
    coupon: float,
    maturity_date: date,
    first_delivery_date: date,
    cf_table: CFTable | None = None,
    futures_root: str = "TY",
) -> float | None:
    """
    Look up conversion factor from CME table.

    Args:
        coupon: Annual coupon rate as percentage (e.g., 4.125).
        maturity_date: Bond maturity date.
        first_delivery_date: First delivery date of futures contract.
        cf_table: Pre-loaded CF table, or None to load default.
        futures_root: Futures root to determine which sheet to use.

    Returns:
        Conversion factor if found, None otherwise.
    """
    months = _rounded_months(futures_root, maturity_date, first_delivery_date)
    if cf_table is None:
        cf_table = load_cme_cf_table(sheet_name=CME_SHEET_NAMES[futures_root])
    years, remainder = divmod(months, 12)
    key = f"{years}—{remainder}"
    # CME publishes coupons in eighths of a percentage point.
    for rate in (coupon, round(coupon * 8) / 8):
        if rate in cf_table and key in cf_table[rate]:
            return cf_table[rate][key]
    return None


lookup_conversion_factor = lookup_cf_from_table


def months_to_maturity(maturity_date: date, first_delivery_date: date) -> int:
    """
    Calculate months from first delivery to maturity.

    CME uses first day of delivery month for calculations.

    Args:
        maturity_date: Bond maturity date.
        first_delivery_date: First delivery date of futures contract.

    Returns:
        Whole months to maturity.
    """
    return max(
        0,
        (maturity_date.year - first_delivery_date.year) * 12
        + maturity_date.month
        - first_delivery_date.month,
    )


def calculate_conversion_factor(
    coupon_rate: float,
    maturity_date: date,
    first_delivery_date: date,
    futures_root: str = "TY",
) -> float:
    """Price $1 par at a 6% semiannual yield, given a decimal annual coupon."""
    months = _rounded_months(futures_root, maturity_date, first_delivery_date)
    if not months:
        return 1.0

    # Value the principal and all later coupons at the next coupon date.
    # Subtract one month before divmod so a full period has six months left.
    periods, remainder = divmod(months - 1, 6)
    until_coupon = (remainder + 1) / 6
    coupon = coupon_rate / 2
    discount = 1.03 ** (-periods)
    at_next_coupon = coupon + discount + coupon * (1 - discount) / 0.03
    accrued = coupon * (1 - until_coupon)
    return round(at_next_coupon * 1.03 ** (-until_coupon) - accrued, 4)


def _contract_parts(contract: str) -> tuple[str, date]:
    match = re.fullmatch(
        r"([A-Z0-9]+)([HMUZ])([0-9]{2}|[0-9]{4})(?:\^[0-9])?", contract
    )
    if not match or match[1] not in CME_SHEET_NAMES:
        raise ValueError(f"Invalid Treasury futures contract: {contract}")
    year = int(match[3]) + (2000 if len(match[3]) == 2 else 0)
    return match[1], get_first_delivery_date(match[2], year)


class ConversionFactorFetcher:
    """
    Fetch and store conversion factors from various sources.

    Supports:
    - Manual calculation using CME formula
    - Parsing CME Excel/CSV exports
    - Database storage and retrieval
    """

    def __init__(self, conn: psycopg.Connection[dict[str, Any]] | None = None):
        """
        Initialize the fetcher.

        Args:
            conn: Optional database connection for storage/retrieval.
        """
        self.conn = conn

    def calculate(
        self,
        coupon_rate: float,
        maturity_date: date,
        first_delivery_date: date,
        bond_cusip: str = "",
        futures_contract: str = "",
    ) -> ConversionFactorResult:
        """
        Calculate CF using CME formula.

        Args:
            coupon_rate: Annual coupon as decimal (0.04125 for 4.125%).
            maturity_date: Bond maturity date.
            first_delivery_date: First delivery of futures contract.
            bond_cusip: Optional CUSIP for result tracking.
            futures_contract: Optional contract code (e.g., 'TYH26').

        Returns:
            ConversionFactorResult with calculated CF.
        """
        cf = calculate_conversion_factor(
            coupon_rate,
            maturity_date,
            first_delivery_date,
            _contract_parts(futures_contract)[0] if futures_contract else "TY",
        )

        return ConversionFactorResult(
            bond_cusip=bond_cusip,
            futures_contract=futures_contract,
            conversion_factor=cf,
            source="calculated",
            coupon_rate=coupon_rate,
            maturity_date=maturity_date,
            first_delivery_date=first_delivery_date,
        )

    def parse_csv(
        self, filepath: str | Path, *, coupon_unit: str = "percent"
    ) -> list[ConversionFactorResult]:
        """Read long-form CSV. Coupon is in percent (0.875 = 0.875%) unless
        coupon_unit="decimal". Two-digit contract years represent 2000–2099.
        """
        if coupon_unit not in {"percent", "decimal"}:
            raise ValueError("coupon_unit must be 'percent' or 'decimal'")
        required = {"cusip", "contract", "coupon", "maturity", "cf"}
        results = []
        with Path(filepath).open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            headers = [h.strip().lower() for h in reader.fieldnames or []]
            if not required.issubset(headers) or len(set(headers)) != len(headers):
                raise ValueError(
                    "Expected CSV columns: cusip, contract, coupon, maturity, cf"
                )
            reader.fieldnames = headers
            for row in reader:
                if None in row or any(not (row[key] or "").strip() for key in required):
                    raise ValueError(f"Invalid CSV row {reader.line_num}")
                contract = row["contract"].strip().upper()
                _, delivery = _contract_parts(contract)
                coupon, factor = float(row["coupon"]), float(row["cf"])
                if not isfinite(coupon) or not isfinite(factor):
                    raise ValueError(f"Invalid CSV number on row {reader.line_num}")
                results.append(
                    ConversionFactorResult(
                        bond_cusip=row["cusip"].strip(),
                        futures_contract=contract,
                        conversion_factor=factor,
                        source="cme_csv",
                        coupon_rate=coupon / 100
                        if coupon_unit == "percent"
                        else coupon,
                        maturity_date=self._parse_date(row["maturity"]),
                        first_delivery_date=delivery,
                    )
                )
        return results

    import_cme_csv = parse_csv

    def _parse_date(self, date_str: str) -> date:
        """Parse date from various formats."""
        from datetime import datetime

        formats = [
            "%Y-%m-%d",
            "%m/%d/%Y",
            "%m/%d/%y",
            "%d-%b-%Y",
            "%d-%b-%y",
            "%B %d, %Y",
        ]

        for fmt in formats:
            try:
                return datetime.strptime(date_str.strip(), fmt).date()
            except ValueError:
                continue

        raise ValueError(f"Cannot parse date: {date_str}")

    def store(
        self,
        results: list[ConversionFactorResult],
        futures_contract_id: int,
    ) -> int:
        """
        Store conversion factors in the database.

        Args:
            results: List of CF results to store.
            futures_contract_id: FK to futures_contracts table.

        Returns:
            Number of rows inserted.
        """
        if not self.conn:
            raise RuntimeError("No database connection provided")

        with self.conn.cursor() as cur:
            cur.executemany(
                """
                    INSERT INTO conversion_factors
                        (futures_contract_id, bond_cusip, conversion_factor,
                         source, effective_date)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (futures_contract_id, bond_cusip) DO UPDATE SET
                        conversion_factor = EXCLUDED.conversion_factor,
                        source = EXCLUDED.source,
                        effective_date = EXCLUDED.effective_date
                    """,
                [
                    (
                        futures_contract_id,
                        r.bond_cusip,
                        r.conversion_factor,
                        r.source,
                        r.first_delivery_date,
                    )
                    for r in results
                ],
            )

        self.conn.commit()
        return len(results)

    save_conversion_factors = store

    def get(
        self,
        futures_contract_id: int,
        bond_cusip: str | None = None,
    ) -> list[dict]:
        """
        Retrieve conversion factors from database.

        Args:
            futures_contract_id: FK to futures_contracts table.
            bond_cusip: Optional filter by CUSIP.

        Returns:
            List of CF records as dicts.
        """
        if not self.conn:
            raise RuntimeError("No database connection provided")

        with self.conn.cursor() as cur:
            if bond_cusip:
                cur.execute(
                    """
                    SELECT bond_cusip, conversion_factor, source, effective_date
                    FROM conversion_factors
                    WHERE futures_contract_id = %s AND bond_cusip = %s
                    """,
                    (futures_contract_id, bond_cusip),
                )
            else:
                cur.execute(
                    """
                    SELECT bond_cusip, conversion_factor, source, effective_date
                    FROM conversion_factors
                    WHERE futures_contract_id = %s
                    ORDER BY bond_cusip
                    """,
                    (futures_contract_id,),
                )

            rows = cur.fetchall()
            return [
                {
                    "bond_cusip": row["bond_cusip"],
                    "conversion_factor": row["conversion_factor"],
                    "source": row["source"],
                    "effective_date": row["effective_date"],
                }
                for row in rows
            ]
