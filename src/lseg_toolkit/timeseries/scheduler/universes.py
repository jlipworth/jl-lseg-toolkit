"""
Instrument universe builders.

Maps instrument group names to lists of InstrumentSpec from constants.py.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from lseg_toolkit.timeseries.constants import (
    ASIAN_BOND_FUTURES_MAPPING,
    BENCHMARK_FIXINGS,
    COMMODITY_FUTURES_MAPPING,
    EQUITY_INDEX_RICS,
    EUR_FRA_TENORS,
    EUR_IRS_TENORS,
    EUR_OIS_TENORS,
    EURIBOR_RICS,
    EUROPEAN_FUTURES_MAPPING,
    FX_FUTURES_MAPPING,
    FX_SPOT_RICS,
    G7_OIS_CURRENCIES,
    G7_OIS_TENORS,
    GBP_FRA_TENORS,
    GBP_IRS_TENORS,
    GBP_OIS_TENORS,
    INDEX_FUTURES_MAPPING,
    SOVEREIGN_YIELD_RICS,
    STIR_FUTURES_RICS,
    TREASURY_FUTURES_MAPPING,
    USD_FRA_TENORS,
    USD_IRS_TENORS,
    USD_OIS_TENORS,
    USD_REPO_RICS,
    VOLATILITY_INDEX_RICS,
    get_eur_ois_ric,
    get_fra_ric,
    get_g7_irs_ric,
    get_g7_ois_ric,
)
from lseg_toolkit.timeseries.enums import AssetClass, DataShape
from lseg_toolkit.timeseries.fed_funds import get_ff_continuous_symbol
from lseg_toolkit.timeseries.stir_futures import get_continuous_ric


@dataclass
class InstrumentSpec:
    """Specification for an instrument to extract."""

    symbol: str
    ric: str
    asset_class: AssetClass
    data_shape: DataShape
    name: str | None = None


def build_universe(group: str) -> list[InstrumentSpec]:
    """
    Build instrument universe for a given group.

    Args:
        group: Instrument group name (e.g., 'treasury_futures', 'fx_spot')

    Returns:
        List of InstrumentSpec objects for the group.

    Raises:
        ValueError: If group is unknown.
    """
    builder = _BUILDERS.get(group)
    if builder is None:
        available = ", ".join(sorted(_BUILDERS))
        raise ValueError(f"Unknown instrument group: {group}. Available: {available}")

    return builder()


def get_available_groups() -> list[str]:
    """Get list of all available instrument groups."""
    return list(_BUILDERS)


def _specs_from_mapping(
    mapping: dict[str, str],
    asset_class: AssetClass,
    shape: DataShape,
    name: str,
    symbol: str = "{}",
) -> list[InstrumentSpec]:
    """Use the mapping key in the display name and internal symbol."""
    return [
        InstrumentSpec(symbol.format(key), ric, asset_class, shape, name.format(key))
        for key, ric in mapping.items()
    ]


def _futures(
    mapping: dict[str, str],
    description: str,
    asset_class: AssetClass = AssetClass.BOND_FUTURES,
) -> list[InstrumentSpec]:
    return [
        InstrumentSpec(
            "HSI_FUT" if symbol == "HSI" else symbol,
            f"{root}c1",
            asset_class,
            DataShape.OHLCV,
            f"{symbol} {description} Future",
        )
        for symbol, root in mapping.items()
    ]


def _build_stir_futures() -> list[InstrumentSpec]:
    continuous = {
        name: ric
        for name, ric in STIR_FUTURES_RICS.items()
        if "CHAIN" not in name and ric.endswith("c1")
    }
    return _specs_from_mapping(
        continuous, AssetClass.STIR_FUTURES, DataShape.OHLCV, "{} STIR Future"
    )


def _build_stir_ff() -> list[InstrumentSpec]:
    """Build FF-only STIR universe for scheduler jobs."""
    return [
        InstrumentSpec(
            symbol=get_ff_continuous_symbol(rank),
            ric=get_continuous_ric("FF", month=rank),
            asset_class=AssetClass.STIR_FUTURES,
            data_shape=DataShape.OHLCV,
            name=(
                "30-Day Fed Funds Continuous"
                if rank == 1
                else f"30-Day Fed Funds Continuous Rank {rank}"
            ),
        )
        for rank in range(1, 13)
    ]


def _tenor_specs(
    tenors: list[str],
    ric_for: Callable[[str], str],
    asset_class: AssetClass,
    symbol: str,
    description: str,
) -> list[InstrumentSpec]:
    return [
        InstrumentSpec(
            symbol.format(tenor),
            ric_for(tenor),
            asset_class,
            DataShape.RATE,
            f"{description} {tenor}",
        )
        for tenor in tenors
    ]


def _ois(currency: str, tenors: list[str]) -> list[InstrumentSpec]:
    # EUR has a dedicated ESTR curve with different tenors and symbols.
    if currency == "EUR":
        return _tenor_specs(
            tenors, get_eur_ois_ric, AssetClass.OIS, "EUREST{}", "EUR ESTR OIS"
        )
    return _tenor_specs(
        tenors,
        partial(get_g7_ois_ric, currency),
        AssetClass.OIS,
        currency + "{}OIS",
        f"{currency} OIS",
    )


def _build_ois_g7(*, exclude: tuple[str, ...] = ()) -> list[InstrumentSpec]:
    return [
        spec
        for currency in G7_OIS_CURRENCIES
        if currency not in exclude
        for spec in _ois(
            currency, EUR_OIS_TENORS if currency == "EUR" else G7_OIS_TENORS
        )
    ]


def _irs(currency: str, tenors: list[str]) -> list[InstrumentSpec]:
    return _tenor_specs(
        tenors,
        partial(get_g7_irs_ric, currency),
        AssetClass.IRS,
        currency + "IRS{}",
        f"{currency} IRS",
    )


def _fra(currency: str, tenors: list[str]) -> list[InstrumentSpec]:
    return _tenor_specs(
        tenors,
        partial(get_fra_ric, currency),
        AssetClass.FRA,
        currency + "{}FRA",
        f"{currency} FRA",
    )


def _yields(country: str, prefix: str, description: str) -> list[InstrumentSpec]:
    return _specs_from_mapping(
        SOVEREIGN_YIELD_RICS[country],
        AssetClass.GOVT_YIELD,
        DataShape.BOND,
        description + " {}",
        prefix + "{}",
    )


def _build_sovereign_g7() -> list[InstrumentSpec]:
    return [
        spec
        for country in ("US", "DE", "GB", "FR", "IT", "CA", "AU", "CH")
        if country in SOVEREIGN_YIELD_RICS
        for spec in _yields(country, country, f"{country} Govt")
    ]


_BUILDERS: dict[str, Callable[[], list[InstrumentSpec]]] = {
    "treasury_futures": partial(_futures, TREASURY_FUTURES_MAPPING, "Treasury"),
    "european_bond_futures": partial(
        _futures, EUROPEAN_FUTURES_MAPPING, "European Bond"
    ),
    "asian_bond_futures": partial(_futures, ASIAN_BOND_FUTURES_MAPPING, "Asian Bond"),
    "index_futures": partial(
        _futures, INDEX_FUTURES_MAPPING, "Index", AssetClass.INDEX_FUTURES
    ),
    "fx_futures": partial(_futures, FX_FUTURES_MAPPING, "FX", AssetClass.FX_FUTURES),
    "commodity_futures": partial(
        _futures, COMMODITY_FUTURES_MAPPING, "Commodity", AssetClass.COMMODITY_FUTURES
    ),
    "stir_futures": _build_stir_futures,
    "stir_ff": _build_stir_ff,
    "fx_spot": partial(
        _specs_from_mapping,
        FX_SPOT_RICS,
        AssetClass.FX_SPOT,
        DataShape.QUOTE,
        "{} Spot",
    ),
    "ois_usd": partial(_ois, "USD", USD_OIS_TENORS),
    "ois_eur": partial(_ois, "EUR", EUR_OIS_TENORS),
    "ois_gbp": partial(_ois, "GBP", GBP_OIS_TENORS),
    "ois_g7": _build_ois_g7,
    "ois_g7_other": partial(_build_ois_g7, exclude=("USD", "EUR", "GBP")),
    "irs_usd": partial(_irs, "USD", USD_IRS_TENORS),
    "irs_eur": partial(_irs, "EUR", EUR_IRS_TENORS),
    "irs_gbp": partial(_irs, "GBP", GBP_IRS_TENORS),
    "fra_usd": partial(_fra, "USD", USD_FRA_TENORS),
    "fra_eur": partial(_fra, "EUR", EUR_FRA_TENORS),
    "fra_gbp": partial(_fra, "GBP", GBP_FRA_TENORS),
    "repo_usd": partial(
        _specs_from_mapping,
        USD_REPO_RICS,
        AssetClass.REPO,
        DataShape.RATE,
        "USD Repo {}",
        "USREPO{}",
    ),
    "ust_yields": partial(_yields, "US", "UST", "US Treasury"),
    "de_yields": partial(_yields, "DE", "DE", "German Bund"),
    "gb_yields": partial(_yields, "GB", "GB", "UK Gilt"),
    "sovereign_g7": _build_sovereign_g7,
    "equity_indices": partial(
        _specs_from_mapping,
        EQUITY_INDEX_RICS,
        AssetClass.EQUITY_INDEX,
        DataShape.OHLCV,
        "{} Index",
    ),
    "volatility_indices": partial(
        _specs_from_mapping,
        VOLATILITY_INDEX_RICS,
        AssetClass.EQUITY_INDEX,
        DataShape.OHLCV,
        "{} Volatility",
    ),
    "benchmark_fixings": partial(
        _specs_from_mapping,
        BENCHMARK_FIXINGS,
        AssetClass.FIXING,
        DataShape.FIXING,
        "{} Fixing",
    ),
    "euribor_fixings": partial(
        _specs_from_mapping,
        EURIBOR_RICS,
        AssetClass.FIXING,
        DataShape.FIXING,
        "EURIBOR {} Fixing",
        "EURIBOR{}",
    ),
}
