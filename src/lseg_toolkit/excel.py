"""
Excel export utilities for financial reports.

Common Excel formatting and export functionality shared across projects.
"""

import math
import os
import re
from datetime import date, datetime
from decimal import Decimal
from numbers import Real
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import pandas as pd
import xlsxwriter

from .constants import (
    EXCEL_DECIMAL_PLACES,
    EXCEL_DEFAULT_FONT,
    EXCEL_DEFAULT_FONT_SIZE,
    EXCEL_MAX_SHEET_NAME_LENGTH,
    MARKET_CAP_DIVISOR_MILLIONS,
)
from .shared.statistics import normalize_sector_series

MILLIONS = MARKET_CAP_DIVISOR_MILLIONS
MAIN_METRICS = (
    ("Mkt Cap (M)", "Company Market Cap", MILLIONS),
    ("Share Price", "Price Close", 1),
    ("YTD %", "YTD Total Return", 100),
    ("Since Last Earns %", "Since Last Earnings Return", 100),
    ("1 Mo %", "1 Month Total Return", 100),
    ("3 Mo %", "3 Month Total Return", 100),
    ("6 Mo %", "6 Month Total Return", 100),
    ("1Y %", "1 Year Total Return", 100),
    ("2Y %", "2 Year Total Return", 100),
    ("3Y %", "3 Year Total Return", 100),
    ("5Y %", "5 Year Total Return", 100),
)
CONSENSUS = (
    ("Revenue", "Revenue - Mean", "currency", MILLIONS),
    ("EBITDA", "EBITDA - Mean", "currency", MILLIONS),
    ("EPS", "Earnings Per Share - Mean", "currency", 1),
)
VALUATION = (
    ("P/E (LTM)", "P/E (Daily Time Series Ratio)", "ratio", 1),
    ("P/E (NTM)", "P/E NTM", "ratio", 1),
    (
        "EV/EBITDA (LTM)",
        "Enterprise Value To EBITDA (Daily Time Series Ratio)",
        "ratio",
        1,
    ),
    ("EV/EBITDA (NTM)", "EV/EBITDA NTM", "ratio", 1),
    ("P/B", "Price To Book Value Per Share (Daily Time Series Ratio)", "ratio", 1),
    ("P/FCF (LTM)", "P/FCF LTM", "ratio", 1),
)
FINANCIAL = (
    ("Net Debt (M)", "Net Debt", "currency", MILLIONS),
    ("Net Debt / EBITDA (NTM)", "Net Debt to EBITDA NTM", "ratio", 1),
    ("Net Debt % of EV", "Net Debt % of EV", "percent", 100),
    ("Dividend Yield", "Dividend Yield", "percent", 100),
)


def _cell(value: Any) -> Any:
    """Return an Excel scalar, preserving wall time and genuine zeros."""
    if isinstance(value, pd.Series):
        value = value.iloc[0] if len(value) else None
    if isinstance(value, (list, tuple, dict)):
        return str(value)
    if pd.isna(value) or (
        isinstance(value, Real | Decimal) and not math.isfinite(float(value))
    ):
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    return value


def _write_cell(sheet: Any, row: int, col: int, value: Any, fmt: Any) -> None:
    # XlsxWriter recognizes {=...} even with strings_to_formulas disabled.
    if isinstance(value, str):
        sheet.write_string(row, col, value, fmt)
    else:
        sheet.write(row, col, value, fmt)


def _metric(value: Any, divisor: int) -> float | str:
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return "N/A"
    return number / divisor if math.isfinite(number) else "N/A"


class ExcelExporter:
    """
    Utility class for exporting financial data to formatted Excel files.

    Features:
    - Standardized formatting (Book Antiqua font, 2 decimal places)
    - Multi-sheet workbooks
    - Automatic column width adjustment
    - Number formatting for financial data
    """

    DEFAULT_FONT = EXCEL_DEFAULT_FONT
    DEFAULT_FONT_SIZE = EXCEL_DEFAULT_FONT_SIZE
    DECIMAL_PLACES = EXCEL_DECIMAL_PLACES

    def __init__(self, output_path: Path):
        """
        Initialize Excel exporter.

        Args:
            output_path: Path where Excel file will be saved
        """
        self.output_path = Path(output_path)
        self._formats: dict[tuple, Any] = {}
        self._names: set[str] = set()
        self._tables: dict[str, Any] = {}
        self.writer: pd.ExcelWriter | None = None
        self.workbook: xlsxwriter.Workbook | None = None

    def __enter__(self):
        self._formats.clear()
        self._names.clear()
        self._tables.clear()
        # Own the stream so a failure in pandas' serialization cannot leak it.
        self._file = NamedTemporaryFile(
            dir=self.output_path.parent, suffix=".xlsx", delete=False
        )
        self._temp = Path(self._file.name)
        try:
            self.writer = pd.ExcelWriter(
                self._file,
                engine="xlsxwriter",
                engine_kwargs={
                    "options": {"strings_to_formulas": False, "strings_to_urls": False}
                },
            )
            self.workbook = self.writer.book
        except BaseException:
            self._file.close()
            self._temp.unlink(missing_ok=True)
            raise
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            try:
                if self.writer is not None:
                    self.writer.close()
            finally:
                self._file.close()
            if exc_type is None:
                os.replace(self._temp, self.output_path)
        finally:
            self._temp.unlink(missing_ok=True)
            self._tables.clear()
            self.writer = self.workbook = None

    def _worksheet(self, name: str):
        """Allocate a valid, case-insensitively unique name across all sheet types."""
        base = re.sub(r"[\\/?*\[\]:\x00-\x1f]", "-", name).strip(" '") or "Unknown"
        limit = EXCEL_MAX_SHEET_NAME_LENGTH
        candidate = base[:limit].rstrip(" '")
        counter = 1
        while candidate.casefold() in self._names:
            counter += 1
            suffix = f" ({counter})"
            candidate = base[: limit - len(suffix)] + suffix
        self._names.add(candidate.casefold())
        return self._workbook.add_worksheet(candidate)

    @property
    def _workbook(self) -> xlsxwriter.Workbook:
        """
        Get workbook instance, ensuring it's initialized.

        Returns:
            xlsxwriter Workbook instance

        Raises:
            RuntimeError: If used outside context manager
        """
        if self.workbook is None:
            raise RuntimeError("ExcelExporter must be used within context manager")
        return self.workbook

    def get_standard_format(self, **kwargs) -> xlsxwriter.format.Format:
        """
        Get standard cell format with Book Antiqua font.

        Args:
            **kwargs: Additional format properties

        Returns:
            xlsxwriter Format object
        """
        format_props = {
            "font_name": self.DEFAULT_FONT,
            "font_size": self.DEFAULT_FONT_SIZE,
            "num_format": f"0.{self.DECIMAL_PLACES * '0'}",
        }
        format_props.update(kwargs)
        key = tuple(sorted(format_props.items()))
        if key not in self._formats:
            self._formats[key] = self._workbook.add_format(format_props)
        return self._formats[key]

    def get_header_format(self) -> xlsxwriter.format.Format:
        """Get format for header rows."""
        return self.get_standard_format(bold=True, bg_color="#D3D3D3")

    def write_summary_sheet(
        self,
        sheet_name: str,
        params: dict[str, Any],
        statistics: dict[str, Any],
        sector_breakdown: dict[str, Any] | None = None,
        report_title: str = "Earnings Report Summary",
    ):
        """Write report metadata, summary statistics and optional sector counts."""
        sheet = self._worksheet(sheet_name)
        cell = self.get_standard_format()
        title = self.get_standard_format(bold=True, font_size=12)
        sheet.write_string(0, 0, report_title, title)
        sheet.write(1, 0, "Generated:", cell)
        sheet.write(1, 1, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), cell)

        sheet.write(3, 0, "Report Parameters", self.get_header_format())
        row = 4
        for key, value in params.items():
            sheet.write_string(row, 0, key, cell)
            sheet.write_string(row, 1, str(value), cell)
            row += 1

        row = self._write_statistics(sheet, row + 1, statistics)
        if sector_breakdown:
            self._write_sector_breakdown(sheet, row + 1, sector_breakdown)

        sheet.set_column(0, 0, 30)
        sheet.set_column(1, 1, 25)
        sheet.set_column(2, 2, 15)
        sheet.set_column(3, 4, 20)

    def _write_statistics(
        self, sheet: Any, row: int, statistics: dict[str, Any]
    ) -> int:
        """Write top-level statistics and return the first free row."""
        sheet.write(row, 0, "Summary Statistics", self.get_header_format())
        row += 1
        cell = self.get_standard_format()
        currency = self.get_standard_format(num_format="$#,##0.00")
        integer = self.get_standard_format(num_format="0")
        for key, raw in statistics.items():
            sheet.write_string(row, 0, key, cell)
            value = _cell(raw)
            fmt = cell
            if "Market Cap" in key or "Mkt Cap" in key:
                fmt = currency
            elif isinstance(value, (int, float)) and value == int(value):
                value, fmt = int(value), integer
            _write_cell(sheet, row, 1, value, fmt)
            row += 1
        return row

    def _write_sector_breakdown(
        self, sheet: Any, row: int, breakdown: dict[str, Any]
    ) -> None:
        header = self.get_header_format()
        cell = self.get_standard_format()
        currency = self.get_standard_format(num_format="$#,##0.00")
        integer = self.get_standard_format(num_format="0")
        labels = [
            "Sector",
            "Count",
            "% of Total",
            "Avg Mkt Cap (M)",
            "Median Mkt Cap (M)",
        ]
        sheet.write(row, 0, "Sector Breakdown", header)
        sheet.write_row(row + 1, 0, labels, header)
        for i, (sector, data) in enumerate(breakdown.items(), start=row + 2):
            sheet.write_string(i, 0, sector, cell)
            _write_cell(sheet, i, 1, _cell(data["count"]), integer)
            sheet.write(i, 2, f"{data['percentage']:.1f}%", cell)
            _write_cell(sheet, i, 3, _cell(data.get("avg_market_cap")), currency)
            _write_cell(sheet, i, 4, _cell(data.get("median_market_cap")), currency)

    @staticmethod
    def generate_filename(base_name: str, include_date: bool = True) -> str:
        """
        Generate standardized filename with optional date stamp.

        Args:
            base_name: Base name for file
            include_date: Whether to append current date

        Returns:
            Filename string
        """
        if include_date:
            date_str = datetime.now().strftime("%Y%m%d")
            return f"{base_name}_{date_str}.xlsx"
        return f"{base_name}.xlsx"

    def write_report(
        self,
        df: pd.DataFrame,
        *,
        sector_col: str,
        params: dict[str, Any],
        statistics: dict[str, Any],
        sector_breakdown: dict[str, Any],
        report_title: str = "Earnings Report Summary",
        timezone: str | None = None,
        screener_columns: list[str] | None = None,
    ) -> None:
        """Write the summary and each sector in a single grouping pass."""
        self.write_summary_sheet(
            "Summary", params, statistics, sector_breakdown, report_title
        )
        if df.empty:
            return
        groups = (
            normalize_sector_series(df[sector_col])
            if sector_col in df
            else pd.Series("Unknown", index=df.index)
        )
        if screener_columns is not None:
            df = df[[c for c in screener_columns if c in df]]
        for sector, frame in df.groupby(groups, sort=False, observed=True):
            if screener_columns is not None:
                self.write_screener_dataframe(frame, str(sector))
            else:
                self.write_sector_sheet_with_details(
                    str(sector), frame, timezone=timezone
                )

    def write_dataframe(
        self,
        df: pd.DataFrame,
        sheet_name: str,
        startrow: int = 0,
        startcol: int = 0,
        include_index: bool = False,
        auto_width: bool = True,
    ):
        """Write a table, keeping any index levels before the data columns."""
        if df is None or df.empty:
            return
        self._write_table(df, sheet_name, include_index, startrow, startcol, auto_width)

    def write_screener_dataframe(
        self, df: pd.DataFrame, sheet_name: str, include_index: bool = False
    ):
        """Write a filterable screener table with financial display formats."""
        self._write_table(df, sheet_name, include_index, screener=True)

    @staticmethod
    def _screener_format(name: str) -> str:
        name = name.lower()
        if name in {"ric", "company name", "sector"}:
            return "@"
        if any(
            term in name
            for term in ("mkt cap", "market cap", "share price", "price close")
        ):
            return "$#,##0.00"
        if "date" in name:
            return "yyyy-mm-dd"
        if any(term in name for term in ("%", "return", "yield")):
            return '0.00"%"'
        if any(
            term in name
            for term in (
                "p/e",
                "ev/",
                "ev /",
                "p/b",
                "p/fcf",
                "debt to",
                "p/iv",
                "price / intrinsic",
            )
        ):
            return '0.00"x"'
        return "#,##0.00"

    def _write_table(
        self,
        df: pd.DataFrame,
        sheet_name: str,
        include_index: bool,
        startrow: int = 0,
        startcol: int = 0,
        auto_width: bool = True,
        screener: bool = False,
    ):
        # Only generic tables support multiple writes at explicit offsets.
        # Key by the requested name so sanitized sector names never collide.
        if screener:
            sheet = self._worksheet(sheet_name)
        else:
            if sheet_name not in self._tables:
                self._tables[sheet_name] = self._worksheet(sheet_name)
            sheet = self._tables[sheet_name]
        levels = df.index.nlevels if include_index else 0
        names = [*df.index.names, *df.columns] if include_index else list(df.columns)
        header = self.get_header_format()
        date_fmt = self.get_standard_format(num_format="yyyy-mm-dd")
        datetime_fmt = self.get_standard_format(num_format="yyyy-mm-dd hh:mm:ss")
        formats = []
        widths = []
        for i, name in enumerate(names):
            label = "" if name is None else str(name)
            sheet.write_string(startrow, startcol + i, label, header)
            fmt = (
                self._screener_format(label) if screener and i >= levels else "General"
            )
            formats.append(self.get_standard_format(num_format=fmt))
            widths.append(max(len(label) + 2, 10 if screener else 0))

        for offset, values in enumerate(df.itertuples(index=False, name=None)):
            if include_index:
                index = df.index[offset]
                values = (*index, *values) if levels > 1 else (index, *values)
            for i, raw in enumerate(values):
                value = _cell(raw)
                fmt = formats[i]
                if isinstance(value, date):
                    fmt = (
                        date_fmt
                        if screener or not isinstance(value, datetime)
                        else datetime_fmt
                    )
                _write_cell(sheet, startrow + 1 + offset, startcol + i, value, fmt)
                if auto_width and value is not None:
                    widths[i] = max(widths[i], len(str(value)) + 2)
        if auto_width:
            for i, width in enumerate(widths, start=startcol):
                sheet.set_column(i, i, min(width, 50 if screener else 255))
        if screener:
            sheet.freeze_panes(1, levels + 2)
            if len(df) and names:
                sheet.autofilter(0, 0, len(df), len(names) - 1)

    def _write_sector_header(self, sheet: Any) -> None:
        headers = [
            "Ticker",
            "Company Name",
            "Earnings Date",
            "Earnings Time",
            *(m[0] for m in MAIN_METRICS),
        ]
        sheet.write_row(0, 0, headers, self.get_header_format())
        sheet.freeze_panes(1, 4)
        sheet.set_column(0, 0, 12)
        sheet.set_column(1, 1, 42)
        sheet.set_column(2, 3, 21)
        sheet.set_column(4, 5, 15)
        sheet.set_column(6, 14, 12)
        sheet.set_column(7, 7, 20)

    @staticmethod
    def _event_columns(positions: dict[str, int], timezone: str | None) -> list[int]:
        if timezone is None:
            timezone = next(
                (
                    name.removeprefix("Event Time (").removesuffix(")")
                    for name in positions
                    if name.startswith("Event Time (") and name.endswith(")")
                ),
                None,
            )
        names = (
            "Instrument",
            "Company Common Name",
            f"Event Start Date Time ({timezone})",
            f"Event Time ({timezone})",
            "Event Time Display",
            "Event Local Date",
            "Event Start Date",
        )
        return [positions.get(name, -1) for name in names]

    @staticmethod
    def _write_event(
        sheet: Any,
        row: int,
        record: tuple,
        columns: list[int],
        main: Any,
        date_format: Any,
    ) -> None:
        ticker, name, local_time, event_time, fallback_time, local_date, start = columns
        _write_cell(sheet, row, 0, _cell(record[ticker]), main)
        _write_cell(sheet, row, 1, _cell(record[name]), main)
        local = _cell(record[local_time])
        display = _cell(record[event_time])
        if isinstance(display, datetime):
            local, display = display, None
        display = display or _cell(record[fallback_time])
        event = local or _cell(record[local_date]) or _cell(record[start])
        if isinstance(event, str):
            event = _cell(pd.to_datetime(event, errors="coerce"))
        if isinstance(event, datetime):
            event = event.date()
        sheet.write(row, 2, event if isinstance(event, date) else None, date_format)
        _write_cell(sheet, row, 3, display, main)

    @staticmethod
    def _detail_sections(
        positions: dict[str, int], fiscal_period_col: str, formats: dict[str, Any]
    ) -> list[tuple]:
        """Resolve each metric's source position and display format once per sheet."""
        sections = []
        for title, prefix, default_period, specs in (
            ("Consensus Estimates - Next Qtr", "FQ1_", "This Quarter", CONSENSUS),
            ("Consensus Estimates - Current FY", "FY1_", "This Year", CONSENSUS),
            ("Valuation Ratios", "", "", VALUATION),
            ("Financial Metrics", "", "", FINANCIAL),
        ):
            fields = [
                ("  " + label, positions.get(prefix + key, -1), divisor, formats[kind])
                for label, key, kind, divisor in specs
            ]
            sections.append(
                (
                    title,
                    positions.get(prefix + fiscal_period_col, -1),
                    default_period,
                    fields,
                )
            )
        return sections

    @staticmethod
    def _write_details(
        sheet: Any, row: int, record: tuple, sections: list[tuple], label_format: Any
    ) -> int:
        first_detail = row
        for title, period_pos, default_period, fields in sections:
            if row != first_detail:
                row += 1
            if default_period:
                period = _cell(record[period_pos]) or default_period
                title = f"{title} (ending {period})"
            sheet.write_string(row, 1, title, label_format)
            row += 1
            for label, pos, divisor, fmt in fields:
                sheet.write(row, 1, label, label_format)
                sheet.write(row, 2, _metric(record[pos], divisor), fmt)
                row += 1
        for detail in range(first_detail, row):
            sheet.set_row(detail, None, None, {"level": 1, "hidden": True})
        return row

    def write_sector_sheet_with_details(
        self,
        sheet_name: str,
        df: pd.DataFrame,
        fiscal_period_col: str = "Fiscal Period",
        timezone: str | None = None,
    ):
        """Write an event row and four collapsible metric sections per release."""
        sheet = self._worksheet(sheet_name)
        self._write_sector_header(sheet)
        main = self.get_standard_format(bold=True, bg_color="#F2F2F2")
        label_format = self.get_standard_format(indent=1, italic=True)
        date_format = self.get_standard_format(
            num_format="ddd, mmm dd, yyyy", bold=True, bg_color="#F2F2F2"
        )
        formats = {
            "number": self.get_standard_format(num_format="#,##0.00"),
            "percent": self.get_standard_format(num_format="0.00%"),
            "ratio": self.get_standard_format(num_format='0.00"x"'),
            "currency": self.get_standard_format(num_format="$#,##0.00"),
        }
        # Resolve all positions once. A trailing None stands for absent metrics.
        positions: dict[str, int] = {}
        for i, name in enumerate(df.columns):
            positions.setdefault(name, i)
        if "Dividend yield" in positions:
            positions.setdefault("Dividend Yield", positions["Dividend yield"])
        event_columns = self._event_columns(positions, timezone)
        metrics = [
            (
                positions.get(key, -1),
                divisor,
                formats["percent" if divisor == 100 else "number"],
            )
            for _, key, divisor in MAIN_METRICS
        ]
        sections = self._detail_sections(positions, fiscal_period_col, formats)
        row = 1
        for values in df.itertuples(index=False, name=None):
            record = (*values, None)
            self._write_event(sheet, row, record, event_columns, main, date_format)
            for col, (pos, divisor, fmt) in enumerate(metrics, start=4):
                sheet.write(row, col, _metric(record[pos], divisor), fmt)
            row = self._write_details(sheet, row + 1, record, sections, label_format)
