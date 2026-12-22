"""
Unit tests for the bond_basis module.

Tests contract generation, date calculations, and constant derivations offline.
Uses mocks for any API calls.
"""

from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from lseg_toolkit.timeseries.bond_basis import (
    BondBasisExtractor,
    ExtractionResult,
    generate_contract_list,
    get_first_delivery_date,
)
from lseg_toolkit.timeseries.bond_basis import conversion_factor as cf
from lseg_toolkit.timeseries.bond_basis.extractor import (
    CONTRACT_MONTHS,
    MONTH_CODE_MAP,
    TREASURY_FUTURES,
)

from .conftest import make_mock_conn


class TestConstants:
    """Test that constants are correctly derived from shared constants."""

    def test_contract_months_quarterly(self):
        """CONTRACT_MONTHS should be quarterly codes (H, M, U, Z)."""
        assert CONTRACT_MONTHS == ["H", "M", "U", "Z"]

    def test_month_code_map_complete(self):
        """MONTH_CODE_MAP should map all quarterly codes to month numbers."""
        assert MONTH_CODE_MAP["H"] == 3  # March
        assert MONTH_CODE_MAP["M"] == 6  # June
        assert MONTH_CODE_MAP["U"] == 9  # September
        assert MONTH_CODE_MAP["Z"] == 12  # December
        assert len(MONTH_CODE_MAP) == 4

    def test_treasury_futures_mapping(self):
        """TREASURY_FUTURES should contain all major Treasury futures."""
        assert "TU" in TREASURY_FUTURES  # 2-Year
        assert "FV" in TREASURY_FUTURES  # 5-Year
        assert "TY" in TREASURY_FUTURES  # 10-Year
        assert "TN" in TREASURY_FUTURES  # Ultra 10-Year
        assert "US" in TREASURY_FUTURES  # T-Bond
        assert "UB" in TREASURY_FUTURES  # Ultra T-Bond

    def test_treasury_futures_cme_symbols(self):
        """TREASURY_FUTURES should have correct CME symbols."""
        assert TREASURY_FUTURES["TU"]["cme"] == "ZT"
        assert TREASURY_FUTURES["FV"]["cme"] == "ZF"
        assert TREASURY_FUTURES["TY"]["cme"] == "ZN"
        assert TREASURY_FUTURES["US"]["cme"] == "ZB"

    def test_treasury_futures_deliverable_chains(self):
        """TREASURY_FUTURES should have deliverable chain RICs."""
        assert TREASURY_FUTURES["TY"]["deliverable_chain"] == "0#TYc1=DLV"
        assert TREASURY_FUTURES["US"]["deliverable_chain"] == "0#USc1=DLV"


class TestFirstDeliveryDate:
    """Test first delivery date calculation."""

    @pytest.mark.parametrize(
        "code, year, month",
        [
            ("H", 2023, 3),
            ("H", 2024, 3),
            ("M", 2024, 6),
            ("U", 2024, 9),
            ("Z", 2024, 12),
            ("H", 2025, 3),
            ("Z", 2026, 12),
        ],
    )
    def test_first_delivery(self, code, year, month):
        assert get_first_delivery_date(code, year) == date(year, month, 1)

    def test_get_first_delivery_invalid_month_code_raises(self):
        """Invalid month code should raise ValueError."""
        with pytest.raises(ValueError) as exc_info:
            get_first_delivery_date("X", 2024)

        assert "Unknown month code" in str(exc_info.value)

    def test_get_first_delivery_lowercase_fails(self):
        """Lowercase month codes should fail (expects uppercase)."""
        with pytest.raises(ValueError):
            get_first_delivery_date("h", 2024)


class TestGenerateContractList:
    """Test contract list generation."""

    def test_generate_single_year(self):
        """Should generate 4 quarterly contracts for single year."""
        contracts = generate_contract_list(2024, 2024)

        assert len(contracts) == 4
        assert contracts[0] == ("H", 2024, date(2024, 3, 1))
        assert contracts[1] == ("M", 2024, date(2024, 6, 1))
        assert contracts[2] == ("U", 2024, date(2024, 9, 1))
        assert contracts[3] == ("Z", 2024, date(2024, 12, 1))
        assert all(isinstance(delivery, date) for _, _, delivery in contracts)

    def test_generate_two_years(self):
        """Should generate 8 contracts across 2 years."""
        contracts = generate_contract_list(2023, 2024)

        assert len(contracts) == 8
        assert contracts[0] == ("H", 2023, date(2023, 3, 1))
        assert contracts[3] == ("Z", 2023, date(2023, 12, 1))
        assert contracts[4] == ("H", 2024, date(2024, 3, 1))
        assert contracts[7] == ("Z", 2024, date(2024, 12, 1))

    def test_generate_contract_list_chronological(self):
        """Contracts should be in chronological order."""
        contracts = generate_contract_list(2023, 2025)

        dates = [d for _, _, d in contracts]
        assert dates == sorted(dates)

    def test_generate_five_year_range(self):
        """Should handle multi-year ranges."""
        contracts = generate_contract_list(2020, 2024)

        assert len(contracts) == 20  # 5 years * 4 quarters

    def test_generate_contract_list_reverse_years_empty(self):
        """Reversed years should generate empty list."""
        contracts = generate_contract_list(2024, 2023)
        assert len(contracts) == 0


class TestExtractionResult:
    """Test ExtractionResult dataclass."""

    def test_extraction_result_defaults(self):
        """Should have sensible defaults."""
        result = ExtractionResult()

        assert result.futures_rows == 0
        assert result.bond_rows == 0
        assert result.repo_rows == 0
        assert result.errors is None

    def test_extraction_result_with_values(self):
        """Should accept custom values."""
        result = ExtractionResult(
            futures_rows=100,
            bond_rows=500,
            repo_rows=200,
            errors=["error1", "error2"],
        )

        assert result.futures_rows == 100
        assert result.bond_rows == 500
        assert result.repo_rows == 200
        assert len(result.errors) == 2


class TestBondBasisExtractorInit:
    """Test BondBasisExtractor initialization."""

    def test_extractor_requires_connection(self):
        """Extractor should require a psycopg connection."""
        mock_conn = MagicMock()
        extractor = BondBasisExtractor(mock_conn)

        assert extractor.conn is mock_conn


@pytest.fixture
def mock_client():
    return MagicMock()


@pytest.fixture
def extractor(mock_db, mock_client):
    conn, _ = mock_db
    return BondBasisExtractor(conn, client=mock_client)


def history_frame(columns, start="2024-01-02"):
    rows = len(next(iter(columns.values())))
    return pd.DataFrame(columns, index=pd.date_range(start, periods=rows))


class TestHistoryBounds:
    """LSEG excludes the first date of daily and the last day of intraday requests."""

    START, END = date(2024, 1, 2), date(2024, 1, 4)

    def fetch(self, client, interval, index):
        client.get_history.return_value = pd.DataFrame(
            {"SETTLE": range(len(index))}, index=pd.to_datetime(index)
        )
        frame = BondBasisExtractor(client=client).get_continuous_futures_history(
            "TY", self.START, self.END, interval
        )
        sent = client.get_history.call_args.kwargs
        return frame, (sent["start"], sent["end"])

    def test_daily_includes_the_start_date(self, mock_client):
        days = ["2024-01-01", "2024-01-02", "2024-01-04"]
        frame, bounds = self.fetch(mock_client, "daily", days)
        assert bounds == ("2024-01-01", "2024-01-04")
        assert frame.index.tolist() == [
            pd.Timestamp("2024-01-02"),
            pd.Timestamp("2024-01-04"),
        ]

    def test_intraday_includes_the_whole_last_day(self, mock_client):
        bars = ["2024-01-02 00:00", "2024-01-04 23:00"]
        frame, bounds = self.fetch(mock_client, "hourly", bars)
        assert bounds == ("2024-01-02T00:00:00Z", "2024-01-04T23:59:59Z")
        assert len(frame) == 2


class TestContinuousFuturesHistory:
    """Test continuous futures history fetching."""

    def test_get_continuous_futures_basic(self, mock_client, extractor):
        """Should fetch continuous front contract (c1)."""
        mock_df = history_frame(
            {
                "OPEN_PRC": [110.0],
                "HIGH_1": [111.0],
                "LOW_1": [109.0],
                "SETTLE": [110.5],
            }
        )
        mock_client.get_history.return_value = mock_df

        result = extractor.get_continuous_futures_history(
            "TY",
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        assert not result.empty
        mock_client.get_history.assert_called_once()
        call_args = mock_client.get_history.call_args
        assert call_args.args[0] == "TYc1"

        fields = call_args.kwargs["fields"]
        assert "SETTLE" in fields
        assert "OPEN_PRC" in fields
        assert "HIGH_1" in fields
        assert "OPINT_1" in fields

    def test_get_continuous_futures_none_returns_empty(self, mock_client, extractor):
        """None response should return empty DataFrame."""
        mock_client.get_history.return_value = None

        result = extractor.get_continuous_futures_history(
            "TY",
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        assert result.empty


class TestDiscreteContractHistory:
    """Test discrete contract history fetching."""

    @pytest.mark.parametrize(
        "year,expected", [(2024, "TYH24"), (2018, "TYH18^1"), (2022, "TYH22^2")]
    )
    def test_discrete_contract_decade_suffix(
        self, mock_client, extractor, year, expected
    ):
        mock_client.get_history.return_value = history_frame({"SETTLE": [110.5]})
        with patch("lseg_toolkit.timeseries.bond_basis.extractor.date") as mock_date:
            mock_date.today.return_value = date(2024, 1, 15)
            extractor.get_discrete_contract_history(
                root="TY",
                month_code="H",
                year=year,
                start_date=date(year, 1, 1),
                end_date=date(year, 3, 31),
            )
        assert mock_client.get_history.call_args.args[0] == expected

    def test_archived_ric_after_delivery_month(self, mock_client):
        extractor = BondBasisExtractor(client=mock_client)
        with patch("lseg_toolkit.timeseries.bond_basis.extractor.date") as mock_date:
            mock_date.today.return_value = date(2026, 1, 1)
            extractor.get_discrete_contract_history(
                "TY", "Z", 2025, date(2025, 1, 1), date(2025, 12, 31)
            )
        mock_client.get_history.assert_called_once()
        assert mock_client.get_history.call_args.args[0] == "TYZ25^2"


class TestDeliverableBasket:
    """Test deliverable basket fetching."""

    def test_get_deliverable_basket_basic(self, mock_client, extractor):
        """Should fetch current deliverable basket."""
        mock_df = pd.DataFrame(
            {
                "Instrument": ["91282CFV8=", "91282CGD5="],
                "DSPLY_NAME": ["T 2.5 05/15/24", "T 2.75 05/15/24"],
                "CF_CLOSE": [100.5, 101.2],
                "COUPN_RATE": [2.5, 2.75],
                "MATUR_DATE": ["2024-05-15", "2024-05-15"],
            }
        )
        mock_client.get_data.return_value = mock_df

        basket = extractor.get_current_deliverable_basket("TY")

        assert len(basket) == 2
        assert basket[0]["cusip"] == "91282CFV8"
        assert basket[0]["coupon_rate"] == 2.5
        mock_client.get_data.assert_called_once()

    def test_get_deliverable_basket_unknown_root(self, mock_client, extractor):
        """Unknown futures root should return empty list."""

        basket = extractor.get_current_deliverable_basket("INVALID")

        assert basket == []
        mock_client.get_data.assert_not_called()

    def test_get_deliverable_basket_no_data(self, mock_client, extractor):
        """No data should return empty list."""
        mock_client.get_data.return_value = None

        basket = extractor.get_current_deliverable_basket("TY")

        assert basket == []


class TestBondPriceHistory:
    """Test bond price history fetching."""

    @pytest.mark.parametrize("identifier", ["91282CFV8", "91282CFV8="])
    def test_bond_price_ric_and_fields(self, mock_client, extractor, identifier):
        """Append a single equals sign to the CUSIP, preserving existing RICs."""
        prices = {"BID": [100.5]}
        if not identifier.endswith("="):
            prices.update(ASK=[100.6], MID_YLD_1=[2.5])
        mock_client.get_history.return_value = history_frame(prices)
        result = extractor.get_bond_price_history(
            identifier, start_date=date(2024, 1, 1), end_date=date(2024, 1, 31)
        )
        assert not result.empty
        call_args = mock_client.get_history.call_args
        assert call_args.args[0] == "91282CFV8="
        fields = call_args.kwargs["fields"]
        assert "BID" in fields
        assert "ASK" in fields
        assert "MID_YLD_1" in fields
        assert "MOD_DURTN" in fields


class TestRepoRateHistory:
    """Test repo rate history fetching."""

    @pytest.mark.parametrize(
        "tenor,ric",
        [("ON", "USONRP="), ("1M", "US1MRP="), ("3M", "US3MRP="), ("SOFR", "USDSOFR=")],
    )
    def test_repo_rate_history(self, mock_client, extractor, tenor, ric):
        prices = {"MID_PRICE": [5.125]}
        if tenor == "ON":
            prices.update(BID=[5.1], ASK=[5.15])
        mock_client.get_history.return_value = history_frame(prices)
        result = extractor.get_repo_rate_history(
            date(2024, 1, 1), date(2024, 1, 31), tenor=tenor
        )
        assert not result.empty
        assert mock_client.get_history.call_args.args[0] == ric
        # LSEG publishes the SOFR fixing in this field only.
        assert "FIXING_1" in mock_client.get_history.call_args.kwargs["fields"]

    def test_get_repo_rate_invalid_tenor(self, mock_client, extractor):
        """Invalid tenor should return empty DataFrame."""

        result = extractor.get_repo_rate_history(
            date(2024, 1, 1), date(2024, 1, 31), "INVALID"
        )

        assert result.empty
        mock_client.get_history.assert_not_called()


class TestExtractAll:
    """Test the extract_all orchestration method."""

    def test_extract_all_basic(self, mock_client, extractor):
        """extract_all should orchestrate all data fetching."""
        # Mock continuous futures
        mock_client.get_history.return_value = history_frame({"SETTLE": [110.5] * 10})

        # Mock deliverable basket
        mock_client.get_data.return_value = pd.DataFrame(
            {
                "Instrument": ["91282CFV8="],
                "DSPLY_NAME": ["T 2.5 05/15/24"],
                "CF_CLOSE": [100.5],
                "COUPN_RATE": [2.5],
                "MATUR_DATE": ["2024-05-15"],
            }
        )

        result = extractor.extract_all(
            root="TY",
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        assert isinstance(result, ExtractionResult)
        assert result.futures_rows == 10
        assert result.bond_rows > 0
        assert result.repo_rows > 0

    def test_extract_all_fetches_all_components(self, mock_client, extractor):
        """extract_all should fetch futures, bonds, and repo rates."""
        mock_client.get_history.return_value = history_frame({"SETTLE": [110.5]})
        mock_client.get_data.return_value = pd.DataFrame(
            {
                "Instrument": ["91282CFV8="],
                "DSPLY_NAME": ["T 2.5 05/15/24"],
                "CF_CLOSE": [100.5],
                "COUPN_RATE": [2.5],
                "MATUR_DATE": ["2024-05-15"],
            }
        )

        extractor.extract_all("TY", date(2024, 1, 1), date(2024, 1, 31))

        # Should call get_history for futures, bonds, and repo rates
        # Should call get_data for deliverable basket
        assert mock_client.get_history.call_count > 0
        assert mock_client.get_data.call_count == 1


def test_all_cme_workbook_entries():
    delivery = date(2026, 3, 1)
    checked = 0
    for root, sheet in [
        ("TU", "2-Year Note Table"),
        ("Z3N", "3-Year Note Table"),
        ("FV", "5-Year Note Table"),
        ("TY", "10-Year Note Table"),
        ("US", "Classic Bond & Ultra Bond Table"),
    ]:
        assert cf.CME_SHEET_NAMES[root] == sheet
        table = cf.load_cme_cf_table(sheet_name=sheet)
        for coupon, factors in table.items():
            for key, expected in factors.items():
                years, months = map(int, key.split("—"))
                month = delivery.month + months - 1
                maturity = date(delivery.year + years + month // 12, month % 12 + 1, 1)
                assert (
                    cf.calculate_conversion_factor(
                        coupon / 100, maturity, delivery, root
                    )
                    == expected
                ), (sheet, coupon, key)
                assert (
                    cf.lookup_cf_from_table(coupon, maturity, delivery, table, root)
                    == expected
                )
                checked += 1
    assert checked == 22218


@pytest.mark.parametrize(
    "root",
    ["TU", "ZT", "FV", "ZF", "Z3N", "3YR", "TY", "ZN", "TN", "US", "ZB", "UB", "UL"],
)
def test_rounding_and_explicit_table(root):
    delivery, maturity = date(2025, 2, 28), date(2027, 1, 1)
    table = {4.0: {"1—11": 0.9642, "1—9": 0.9671}}
    monthly = root in {"TU", "ZT", "FV", "ZF", "Z3N", "3YR"}
    assert cf.lookup_cf_from_table(4, maturity, delivery, table, root) == (
        0.9642 if monthly else 0.9671
    )
    assert cf.calculate_conversion_factor(0.04, maturity, delivery, root) == (
        0.9643 if monthly else 0.9672
    )
    assert cf.lookup_cf_from_table(4, maturity, delivery, {}, root) is None


def test_unsupported_root():
    args = (4, date(2030, 1, 1), date(2026, 1, 1))
    with pytest.raises(ValueError):
        cf.lookup_cf_from_table(*args, cf_table={}, futures_root="XYZ")
    with pytest.raises(ValueError):
        cf.calculate_conversion_factor(*args, futures_root="XYZ")


def test_lookup_cache_and_invalidation(tmp_path, monkeypatch):
    path = tmp_path / "table.xls"
    path.write_bytes(b"one")
    monkeypatch.setattr(cf, "DEFAULT_CF_FILE", path)
    with patch.object(
        pd,
        "read_excel",
        return_value=pd.DataFrame([[None, None]] * 4 + [["Coupon", "3—0"], [1, 0.9]]),
    ) as read:
        table = cf.load_cme_cf_table(path, "3-Year Note Table")
        assert (
            cf.lookup_cf_from_table(
                1, date(2029, 3, 1), date(2026, 3, 1), futures_root="3YR"
            )
            == 0.9
        )
        read.assert_called_once()
        with pytest.raises(TypeError):
            table[1]["3—0"] = 0.1
        import os

        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        cf.load_cme_cf_table(path, "3-Year Note Table")
        assert read.call_count == 2
        stat = path.stat()
        path.write_bytes(b"longer")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        cf.load_cme_cf_table(path, "3-Year Note Table")
        cf.load_cme_cf_table(path, "2-Year Note Table")
        assert read.call_count == 4


def test_csv_units_delivery_and_batched_store(tmp_path, mock_db):
    conn, cursor = mock_db
    fetcher = cf.ConversionFactorFetcher(conn)
    path = tmp_path / "factors.csv"
    path.write_text(
        "CUSIP,Contract,Coupon,Maturity,CF\nA,Z3NH26,0.875,2029-03-01,.9\nB,Z3NH26,4,2029-02-28,.95\n"
    )
    rows = fetcher.parse_csv(path)
    assert rows[0].coupon_rate == pytest.approx(0.00875)
    assert rows[0].first_delivery_date == date(2026, 3, 1)
    assert fetcher.store(rows, 5) == 2
    conn.cursor.assert_called_once()
    cursor.executemany.assert_called_once()
    assert cursor.executemany.call_args.args[1] == [
        (5, "A", 0.9, "cme_csv", date(2026, 3, 1)),
        (5, "B", 0.95, "cme_csv", date(2026, 3, 1)),
    ]
    conn.commit.assert_called_once()
    path.write_text(
        "cusip,contract,coupon,maturity,cf\nA,TYZ25^2,.00875,2033-03-01,.9\n"
    )
    assert fetcher.parse_csv(path, coupon_unit="decimal")[0].coupon_rate == 0.00875
    with pytest.raises(ValueError):
        fetcher.parse_csv(path, coupon_unit="auto")


@pytest.mark.parametrize(
    "csv",
    [
        "Coupon,Maturity,TYZ25",
        "cusip,coupon,cf",
        "cusip,contract,coupon,maturity,cf\nA,TYZ5,.9,2030-01-01,1",
        "cusip,contract,coupon,maturity,cf\nA,TYZ25,,2030-01-01,1",
    ],
)
def test_invalid_csv_layout_or_row(tmp_path, csv):
    path = tmp_path / "invalid.csv"
    path.write_text(csv)
    with pytest.raises(ValueError):
        cf.ConversionFactorFetcher().parse_csv(path)


def test_component_failures_do_not_discard_successes(mock_client):
    data = history_frame({"BID": [1, 2]}, "2025-01-01")
    mock_client.get_data.return_value = pd.DataFrame({"Instrument": ["A=", "B="]})
    mock_client.get_history.side_effect = [
        RuntimeError("futures failed"),
        RuntimeError("bond batch rejected"),
        data,
        RuntimeError("bond failed"),
        RuntimeError("repo batch rejected"),
        data,
        RuntimeError("repo failed"),
        data,
        data,
    ]
    with BondBasisExtractor(client=mock_client) as extractor:
        result = extractor.extract_all("TY", date(2025, 1, 1), date(2025, 1, 2))
    assert result.errors == [
        "futures TY: futures failed",
        "bond B: bond failed",
        "repo 1M: repo failed",
    ]
    assert result.bonds["A"].equals(data) and result.bond_rows == 2
    assert result.repo["SOFR"].equals(data) and result.repo_rows == 6
    assert len(result.basket) == 2
    mock_client.close.assert_not_called()


@pytest.mark.parametrize("invalid", [None, pd.NA, 123, "  "])
def test_malformed_basket_row_does_not_discard_valid_bonds(mock_client, invalid):
    mock_client.get_data.return_value = pd.DataFrame(
        {"Instrument": ["A=", invalid, "B="]}
    )
    mock_client.get_history.return_value = history_frame({"BID": [1]}, "2025-01-01")
    with BondBasisExtractor(client=mock_client) as extractor:
        result = extractor.extract_all("TY", date(2025, 1, 1), date(2025, 1, 2))
    assert result.errors == ["basket TY: invalid Instrument in row 2"]
    assert [bond["cusip"] for bond in result.basket] == ["A", "B"]
    assert list(result.bonds) == ["A", "B"]
    assert result.bond_rows == 2


def test_default_client_and_failed_basket():
    with patch(
        "lseg_toolkit.timeseries.bond_basis.extractor.LSEGDataClient"
    ) as factory:
        client = factory.return_value
        client.get_data.side_effect = RuntimeError("offline")
        client.get_history.return_value = history_frame({"BID": [1]}, "2025-01-01")
        with BondBasisExtractor() as extractor:
            result = extractor.extract_all("TY", date(2025, 1, 1), date(2025, 1, 2))
        client.close.assert_called_once()
        assert result.errors == ["basket TY: offline"]
        assert result.futures.equals(client.get_history.return_value)
        assert result.repo_rows == 4


def test_extract_all_batches_distinct_bond_and_repo_histories(mock_client):
    mock_client.get_data.return_value = pd.DataFrame({"Instrument": ["A=", "B=", "A="]})
    repos = ["USONRP=", "US1MRP=", "US3MRP=", "USDSOFR="]
    mock_client.get_history.side_effect = [
        history_frame({"SETTLE": [110]}, "2025-01-01"),
        history_frame(
            {("B=", "BID"): [None, 101], ("A=", "BID"): [99, None]}, "2025-01-01"
        ),
        pd.DataFrame(
            {"Instrument": repos, "MID_PRICE": [4, 5, 6, 7]},
            index=pd.to_datetime(["2025-01-01"] * 4),
        ),
    ]
    result = BondBasisExtractor(client=mock_client).extract_all(
        "TY", date(2025, 1, 1), date(2025, 1, 2)
    )
    assert [call.args[0] for call in mock_client.get_history.call_args_list] == [
        "TYc1",
        ["A=", "B="],
        repos,
    ]
    assert result.errors == []
    assert result.bond_rows == 2 and result.repo_rows == 4
    assert result.bonds["B"]["BID"].tolist() == [101]
    assert result.repo["SOFR"]["MID_PRICE"].tolist() == [7]


def test_conversion_factor_get_reads_dict_rows():
    record = {
        "bond_cusip": "91282CLW9",
        "conversion_factor": 0.875,
        "source": "manual",
        "effective_date": date(2026, 9, 1),
    }
    conn, _ = make_mock_conn(fetchall=[record])
    assert cf.ConversionFactorFetcher(conn).get(1) == [record]
