"""
Unit tests for the STIR futures module.

Tests contract generation, RIC parsing, and discovery without requiring LSEG connection.
"""

from datetime import date

import pytest

from lseg_toolkit.timeseries.stir_futures import (
    STIR_CONTRACT_SPECS,
    generate_contract_rics,
    get_active_contracts,
    get_chain_ric,
    get_continuous_rank_contract,
    get_continuous_ric,
    get_contract_expiry_month,
    get_front_month_contract,
)


class TestContractGeneration:
    """Test contract RIC generation."""

    @pytest.mark.parametrize(
        "product,months",
        [("FF", "FGHJKMNQUVXZ"), ("SRA", "HMUZ"), ("FEI", "HMUZ"), ("SON", "HMUZ")],
    )
    def test_generate_contracts(self, product, months):
        assert generate_contract_rics(product, 2023, 2023) == [
            f"{product}{month}23" for month in months
        ]

    def test_generate_multi_year_range(self):
        """Should generate contracts across multiple years."""
        rics = generate_contract_rics("FF", 2023, 2024)

        assert len(rics) == 24  # 12 months * 2 years
        assert rics[0] == "FFF23"
        assert rics[11] == "FFZ23"
        assert rics[12] == "FFF24"
        assert rics[23] == "FFZ24"

    def test_generate_single_year(self):
        """Should work for single year (start == end)."""
        rics = generate_contract_rics("SRA", 2025, 2025)

        assert len(rics) == 4
        assert all("25" in ric for ric in rics)

    def test_invalid_product_raises_error(self):
        """Unknown product should raise ValueError."""
        with pytest.raises(ValueError) as exc_info:
            generate_contract_rics("INVALID", 2023, 2024)

        assert "Unknown product" in str(exc_info.value)

    def test_year_suffix_formatting(self):
        """Year suffix should be last 2 digits."""
        rics_2020 = generate_contract_rics("SRA", 2020, 2020)
        rics_2029 = generate_contract_rics("SRA", 2029, 2029)

        assert all("20" in ric for ric in rics_2020)
        assert all("29" in ric for ric in rics_2029)


class TestContractExpiryParsing:
    """Test contract RIC parsing."""

    @pytest.mark.parametrize(
        "ric,year,month",
        [
            ("FFZ24", 2024, 12),
            ("SRAH25", 2025, 3),
            ("FEIM24", 2024, 6),
            ("SONU25", 2025, 9),
        ],
    )
    def test_parse_contract(self, ric, year, month):
        assert get_contract_expiry_month(ric) == (year, month)

    def test_parse_all_month_codes(self):
        """Should correctly parse all 12 month codes."""
        month_codes = "FGHJKMNQUVXZ"
        expected_months = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]

        for code, expected_month in zip(month_codes, expected_months, strict=True):
            ric = f"FF{code}24"
            year, month = get_contract_expiry_month(ric)

            assert year == 2024
            assert month == expected_month

    def test_parse_invalid_ric_returns_none(self):
        """Invalid RIC should return None."""
        result = get_contract_expiry_month("INVALID")

        assert result is None

    def test_parse_missing_year_returns_none(self):
        """RIC without year suffix should return None."""
        result = get_contract_expiry_month("FFZ")

        assert result is None

    def test_parse_ric_with_embedded_month_code(self):
        """RIC like FF24 has F=Jan month code at start - parses as Jan 2024."""
        # Note: FF24 contains 'F' which is a valid month code (January)
        # The regex looks for pattern [FGHJKMNQUVXZ]\d{2}$ at end
        result = get_contract_expiry_month("FF24")

        # 'F24' matches: F=January, 24=2024
        assert result == (2024, 1)


class TestActiveContracts:
    """Test active contract discovery."""

    @pytest.mark.parametrize(
        "product,as_of,suffixes",
        [
            ("FF", date(2024, 1, 15), "F24 G24 H24 J24 K24 M24"),
            ("FF", date(2024, 10, 1), "V24 X24 Z24 F25 G25 H25"),
            ("SRA", date(2024, 1, 15), "H24 M24 U24 Z24"),
            ("SRA", date(2024, 3, 1), "H24 M24 U24 Z24"),
            ("SRA", date(2024, 4, 15), "M24 U24 Z24 H25"),
            ("SRA", date(2024, 10, 1), "Z24 H25 M25 U25 Z25 H26"),
            ("FEI", date(2024, 1, 15), "H24 M24 U24 Z24"),
            ("SON", date(2024, 1, 15), "H24 M24 U24 Z24"),
        ],
    )
    def test_active_contracts(self, product, as_of, suffixes):
        expected = [product + suffix for suffix in suffixes.split()]
        assert (
            get_active_contracts(product, as_of=as_of, num_contracts=len(expected))
            == expected
        )

    def test_get_active_defaults_to_today(self):
        """Should default to today if as_of not specified."""
        contracts = get_active_contracts("FF", num_contracts=3)

        assert len(contracts) == 3
        # Just verify we got 3 contracts with valid format
        for contract in contracts:
            assert contract.startswith("FF")
            assert len(contract) == 5  # FFX## format

    def test_get_active_large_num_contracts(self):
        """Should handle large num_contracts correctly."""
        contracts = get_active_contracts("FF", as_of=date(2024, 1, 1), num_contracts=36)

        assert len(contracts) == 36  # 3 full years of monthly contracts
        assert contracts[0] == "FFF24"
        assert contracts[12] == "FFF25"
        assert contracts[24] == "FFF26"
        assert contracts[35] == "FFZ26"


@pytest.mark.parametrize("product", ["FF", "SRA", "FEI", "SON"])
def test_chain_and_front_month_rics(product):
    assert get_chain_ric(product) == f"0#{product}:"
    assert (
        get_continuous_ric(product)
        == get_continuous_ric(product, month=1)
        == f"{product}c1"
    )


class TestContinuousRics:
    def test_get_continuous_ff_second(self):
        assert get_continuous_ric("FF", month=2) == "FFc2"

    def test_get_continuous_rank_contract_ff(self):
        """Fed Funds rank contracts should step through monthly contracts."""
        assert get_continuous_rank_contract("FF", date(2025, 9, 30), rank=1) == "FFU25"
        assert get_continuous_rank_contract("FF", date(2025, 9, 30), rank=2) == "FFV25"
        assert get_continuous_rank_contract("FF", date(2025, 9, 30), rank=3) == "FFX25"

    def test_get_continuous_rank_contract_ff_wraps_year(self):
        """Fed Funds rank contracts should wrap year boundaries."""
        assert get_continuous_rank_contract("FF", date(2025, 10, 1), rank=1) == "FFV25"
        assert get_continuous_rank_contract("FF", date(2025, 10, 1), rank=2) == "FFX25"
        assert get_continuous_rank_contract("FF", date(2025, 10, 1), rank=3) == "FFZ25"

    def test_get_front_month_contract_ff_holds_december_through_month_end(self):
        """Fed Funds front month should remain December during December."""
        assert get_front_month_contract("FF", date(2025, 12, 1)) == "FFZ25"
        assert get_front_month_contract("FF", date(2025, 12, 31)) == "FFZ25"
        assert get_front_month_contract("FF", date(2026, 1, 2)) == "FFF26"

    def test_get_continuous_rank_contract_ff_december_boundary(self):
        """Fed Funds rank mapping should roll from Dec 2025 to Jan 2026 correctly."""
        assert get_continuous_rank_contract("FF", date(2025, 12, 1), rank=1) == "FFZ25"
        assert get_continuous_rank_contract("FF", date(2025, 12, 1), rank=2) == "FFF26"
        assert get_continuous_rank_contract("FF", date(2025, 12, 1), rank=3) == "FFG26"
        assert get_continuous_rank_contract("FF", date(2026, 1, 2), rank=1) == "FFF26"


@pytest.mark.parametrize(
    "product,months,name,first_year,field,value",
    [
        ("FF", "monthly", "30-Day Fed Funds", 1988, "cme_symbol", "ZQ"),
        ("SRA", "quarterly", "3-Month SOFR", 2018, "cme_symbol", "SR3"),
        ("FEI", "quarterly", "3-Month Euribor", 1999, "exchange", "EUREX"),
        ("SON", "quarterly", "3-Month SONIA", 2018, "exchange", "ICE"),
    ],
)
def test_contract_specs(product, months, name, first_year, field, value):
    spec = STIR_CONTRACT_SPECS[product]
    assert spec["months"] == months
    assert spec["name"] == name
    assert spec["first_year"] == first_year
    assert spec[field] == value


class TestEdgeCases:
    """Test edge cases and boundary conditions."""

    def test_generate_year_2000_rollover(self):
        """Should handle 2000s decade correctly."""
        rics = generate_contract_rics("FF", 1999, 2000)

        assert "99" in rics[0]  # 1999
        assert "00" in rics[12]  # 2000

    def test_parse_year_2000s(self):
        """Should parse 2000s decade correctly (assumes 20xx)."""
        year, month = get_contract_expiry_month("FFZ00")

        assert year == 2000
        assert month == 12

    def test_active_contracts_from_december(self):
        """Should correctly roll from December to January."""
        contracts = get_active_contracts(
            "FF", as_of=date(2024, 12, 15), num_contracts=3
        )

        assert contracts[0] == "FFZ24"  # Dec 2024
        assert contracts[1] == "FFF25"  # Jan 2025
        assert contracts[2] == "FFG25"  # Feb 2025

    def test_active_quarterly_from_december(self):
        """Quarterly contracts should roll correctly from December."""
        contracts = get_active_contracts(
            "SRA", as_of=date(2024, 12, 15), num_contracts=4
        )

        assert contracts[0] == "SRAZ24"  # Dec 2024
        assert contracts[1] == "SRAH25"  # Mar 2025
        assert contracts[2] == "SRAM25"  # Jun 2025
        assert contracts[3] == "SRAU25"  # Sep 2025


def test_historical_delivery_years_across_century_boundary():
    assert get_contract_expiry_month("FFF88") == (1988, 1)
    assert get_contract_expiry_month("FFZ99^9") == (1999, 12)
    assert get_contract_expiry_month("FFF00") == (2000, 1)


def test_direct_rank_calculation_does_not_enumerate_strip(monkeypatch):
    from lseg_toolkit.timeseries.stir_futures import contracts

    def fail(*args, **kwargs):
        raise AssertionError("unexpected enumeration")

    monkeypatch.setattr(contracts, "get_active_contracts", fail)
    assert (
        contracts.get_continuous_rank_contract("FF", date(2025, 12, 31), 99) == "FFG34"
    )
    assert (
        contracts.get_continuous_rank_contract("SRA", date(2025, 11, 1), 6) == "SRAH27"
    )


@pytest.mark.parametrize("rank", [0, 100])
def test_ff_continuous_helpers_reject_out_of_range_ranks(rank):
    with pytest.raises(ValueError):
        get_continuous_ric("FF", rank)
    with pytest.raises(ValueError):
        get_continuous_rank_contract("FF", date(2026, 1, 1), rank)
