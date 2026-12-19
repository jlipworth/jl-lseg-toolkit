"""Tests for Excel export utilities."""

from datetime import datetime
from unittest.mock import patch
from zipfile import ZipFile

import pandas as pd
import pytest
from openpyxl import load_workbook

from lseg_toolkit.excel import ExcelExporter


class TestExcelExporter:
    """Test cases for ExcelExporter."""

    @pytest.mark.parametrize(
        ("options", "expected"),
        [
            ({}, "test_report_20251027.xlsx"),
            ({"include_date": False}, "test_report.xlsx"),
        ],
    )
    def test_generate_filename(self, options, expected):
        with patch("lseg_toolkit.excel.datetime") as clock:
            clock.now.return_value = datetime(2025, 10, 27)
            assert ExcelExporter.generate_filename("test_report", **options) == expected

    def test_summary_sheet_with_sector_breakdown(self, tmp_path):
        """Test summary sheet with sector breakdown."""
        output_file = tmp_path / "test_summary_sectors.xlsx"

        params = {"Index": "NDX", "Start Date": "2025-10-27", "End Date": "2025-11-03"}

        stats = {"Total Companies": 30, "Total Sectors": 3}

        sector_breakdown = {
            "Technology": {"count": 15, "percentage": 50.0},
            "Healthcare": {"count": 10, "percentage": 33.3},
            "Financials": {"count": 5, "percentage": 16.7},
        }

        with ExcelExporter(output_file) as exporter:
            exporter.write_summary_sheet(
                sheet_name="Summary",
                params=params,
                statistics=stats,
                sector_breakdown=sector_breakdown,
            )

        sheet = load_workbook(output_file)["Summary"]
        values = {row[0]: row[1] for row in sheet.values}
        assert values["Index"] == "NDX"
        assert values["Total Companies"] == 30
        for sector, stats in sector_breakdown.items():
            assert values[sector] == stats["count"]

    @pytest.mark.parametrize("include_index", [False, True])
    def test_write_dataframe(self, tmp_path, include_index):
        path = tmp_path / "data.xlsx"
        df = pd.DataFrame(
            {
                "Company": ["Apple Inc", "Microsoft Corp", "Alphabet Inc"],
                "Ticker": ["AAPL.O", "MSFT.O", "GOOGL.O"],
                "Market Cap (M)": [3000000.50, 2800000.75, 2000000.25],
                "P/E Ratio": [35.5, 38.2, 28.9],
            }
        )
        if include_index:
            df.index = ["A", "B", "C"]
        with ExcelExporter(path) as exporter:
            exporter.write_dataframe(df, sheet_name="Data", include_index=include_index)
        result = pd.read_excel(
            path, sheet_name="Data", index_col=0 if include_index else None
        )
        pd.testing.assert_frame_equal(result, df)

    def test_write_multiple_sheets(self, tmp_path):
        path = tmp_path / "sheets.xlsx"
        sheets = {
            "Sheet1": pd.DataFrame({"A": [1, 2, 3], "B": [4, 5, 6]}),
            "Sheet2": pd.DataFrame({"X": [10, 20], "Y": [30, 40]}),
        }
        with ExcelExporter(path) as exporter:
            for name, df in sheets.items():
                exporter.write_dataframe(df, sheet_name=name)
        result = pd.read_excel(path, sheet_name=None)
        assert list(result) == list(sheets)
        for name, df in sheets.items():
            pd.testing.assert_frame_equal(result[name], df)


def test_event_local_date_and_missing_metrics(tmp_path):
    path = tmp_path / "metrics.xlsx"
    df = pd.DataFrame(
        {
            "Instrument": ["A"],
            "Company Common Name": ["=1+2"],
            "Event Start Date": ["2020-01-01"],
            "Event Start Date Time (Asia/Tokyo)": [
                pd.Timestamp("2020-01-02 05:00", tz="Asia/Tokyo")
            ],
            "Event Time (Asia/Tokyo)": ["05:00 AM JST"],
            "Price Close": [0.0],
            "Company Market Cap": [float("inf")],
            "YTD Total Return": ["0"],
            "Since Last Earnings Return": ["-10"],
            "1 Month Total Return": [float("-inf")],
            "FQ1_Revenue - Mean": ["bad"],
            "FQ1_EBITDA - Mean": ["0"],
            "FQ1_Earnings Per Share - Mean": [pd.NA],
            "EV/EBITDA NTM": [float("nan")],
            "P/E NTM": ["-5.5"],
            "Dividend Yield": ["0"],
        }
    )
    with ExcelExporter(path) as exporter:
        exporter.write_sector_sheet_with_details("Tech", df)
        exporter.write_screener_dataframe(
            pd.DataFrame({"P/E": [float("inf"), 0, float("-inf"), float("nan")]}),
            "Screen",
        )
    book = load_workbook(path)
    sheet = book["Tech"]
    assert sheet["B2"].data_type == "s" and sheet["B2"].value == "=1+2"
    assert sheet["C2"].value == datetime(2020, 1, 2)
    assert sheet["D2"].value == "05:00 AM JST"
    assert [c.value for c in sheet[2][4:9]] == ["N/A", 0, 0, -0.1, "N/A"]
    assert [sheet[f"C{i}"].value for i in (4, 5, 6)] == ["N/A", 0, "N/A"]
    metrics = {row[1]: row[2] for row in sheet.values}
    assert metrics["  EV/EBITDA (NTM)"] == "N/A"
    assert metrics["  P/E (NTM)"] == -5.5
    assert metrics["  Dividend Yield"] == 0
    assert [cell.value for cell in book["Screen"]["A"]] == ["P/E", None, 0, None, None]


def test_included_multiindex_and_aware_dates(tmp_path):
    path = tmp_path / "indexed.xlsx"
    index = pd.MultiIndex.from_tuples([("Energy", "X")], names=["Sector", "RIC"])
    data = pd.DataFrame(
        {
            "Company Name": ["=1+2"],
            "Date": [pd.Timestamp("2020-06-01 16:45", tz="US/Pacific")],
        },
        index=index,
    )
    with ExcelExporter(path) as exporter:
        exporter.write_dataframe(
            data, "Generic", include_index=True, startrow=1, startcol=2
        )
        exporter.write_screener_dataframe(data, "Screen", include_index=True)
    book = load_workbook(path)
    for name, offset, row in [("Generic", 2, 2), ("Screen", 0, 1)]:
        sheet = book[name]
        assert [c.value for c in sheet[row][offset:]] == [
            "Sector",
            "RIC",
            "Company Name",
            "Date",
        ]
        assert [c.value for c in sheet[row + 1][offset:]] == [
            "Energy",
            "X",
            "=1+2",
            datetime(2020, 6, 1, 16, 45),
        ]
        assert sheet[row + 1][offset + 2].data_type == "s"
    assert book["Screen"].auto_filter.ref == "A1:D2"


def test_safe_unique_names_and_summary(tmp_path):
    path = tmp_path / "names.xlsx"
    data = pd.DataFrame({"Instrument": ["A"]})
    name = r"'a/?*\:[]" + ("x" * 40)
    with ExcelExporter(path) as exporter:
        exporter.write_summary_sheet(
            "Summary", {}, {"Market Cap": float("nan")}, report_title="Custom"
        )
        exporter.write_dataframe(data, "SUMMARY")
        exporter.write_screener_dataframe(data, name)
        exporter.write_sector_sheet_with_details(name.upper(), data)
        exporter.write_dataframe(data, "  ")
        assert exporter.get_header_format() is exporter.get_header_format()
    book = load_workbook(path)
    assert book["Summary"]["A1"].value == "Custom"
    assert len({s.casefold() for s in book.sheetnames}) == 5
    for title in book.sheetnames:
        assert 0 < len(title) <= 31
        assert not set(title).intersection(r"\/?*[]:")
        assert not title.startswith("'") and not title.endswith("'")


@pytest.mark.parametrize("failure", ["body", "replace", "close"])
def test_atomic_export(tmp_path, failure):
    path = tmp_path / "report.xlsx"
    path.write_bytes(b"previous report")
    with (
        pytest.raises(OSError),
        patch(
            "lseg_toolkit.excel.os.replace", side_effect=OSError("replace")
        ) as replace,
        ExcelExporter(path) as exporter,
    ):
        exporter.write_dataframe(pd.DataFrame({"A": [1]}), "Data")
        assert path.read_bytes() == b"previous report"
        if failure == "body":
            raise OSError("body")
        if failure == "close":
            handle = exporter.writer._handles.handle
            assert not handle.closed

            def fail_during_save():
                handle.write(b"partial workbook")
                raise OSError("close")

            exporter.writer._save = fail_during_save
    if failure == "close":
        assert handle.closed
    assert replace.call_count == int(failure == "replace")
    assert path.read_bytes() == b"previous report"
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("literal", ["=1+2", "{=1+2}"])
def test_all_export_paths_write_literal_formula_strings(tmp_path, literal):
    path = tmp_path / "literal.xlsx"
    table = pd.DataFrame({literal: [literal]}, index=[literal])
    with ExcelExporter(path) as exporter:
        exporter.write_dataframe(table, "Data", include_index=True)
        exporter.write_screener_dataframe(table, "Screen", include_index=True)
        exporter.write_sector_sheet_with_details(
            "Earnings",
            pd.DataFrame(
                {
                    "Instrument": [literal],
                    "Company Common Name": [literal],
                    "Event Time Display": [literal],
                }
            ),
        )
        exporter.write_summary_sheet(
            "Summary",
            {literal: literal},
            {"Count": literal},
            {literal: {"count": 1, "percentage": 100}},
            report_title=literal,
        )
    with ZipFile(path) as workbook:
        for i in range(1, 5):
            xml = workbook.read(f"xl/worksheets/sheet{i}.xml")
            assert b"<f>" not in xml and b"<f " not in xml
    book = load_workbook(path)
    for name, cells in {
        "Data": ["B1", "A2", "B2"],
        "Screen": ["B1", "A2", "B2"],
        "Earnings": ["A2", "B2", "D2"],
        "Summary": ["A1", "A5", "B5", "B8", "A12"],
    }.items():
        for address in cells:
            cell = book[name][address]
            assert cell.data_type == "s" and cell.value == literal


def test_write_dataframe_reuses_sheet_for_positioned_tables(tmp_path):
    path = tmp_path / "tables.xlsx"
    with ExcelExporter(path) as exporter:
        exporter.write_dataframe(pd.DataFrame({"First": [1]}), "Data", startrow=0)
        exporter.write_dataframe(pd.DataFrame({"Second": [2]}), "Data", startrow=5)
        exporter.write_screener_dataframe(pd.DataFrame({"Sector": ["A"]}), "Data")
    book = load_workbook(path)
    assert book.sheetnames == ["Data", "Data (2)"]
    assert [book["Data"][cell].value for cell in ("A1", "A2", "A6", "A7")] == [
        "First",
        1,
        "Second",
        2,
    ]
    assert book["Data (2)"]["A2"].value == "A"


def test_sector_worksheets_match_summary_for_nan_labels(tmp_path):
    from lseg_toolkit.shared import (
        calculate_sector_breakdown,
        calculate_summary_statistics,
    )

    frame = pd.DataFrame(
        {
            "Sector": ["nan", " NaN ", None, " ", "Unknown", " Tech "],
            "RIC": list("ABCDEF"),
        }
    )
    stats = calculate_summary_statistics(frame, sector_col="Sector")
    breakdown = calculate_sector_breakdown(frame, "Sector")
    path = tmp_path / "sectors.xlsx"
    with ExcelExporter(path) as exporter:
        exporter.write_report(
            frame,
            sector_col="Sector",
            params={},
            statistics=stats,
            sector_breakdown=breakdown,
            screener_columns=["RIC"],
        )
    book = load_workbook(path)
    assert book.sheetnames == ["Summary", "Unknown", "Tech"]
    assert stats["Total Sectors"] == 2
    assert book["Unknown"].max_row - 1 == breakdown["Unknown"]["count"] == 5
