"""Instrument validation, provider aliases and registration for DataCache."""

from __future__ import annotations

import re
from functools import cache
from typing import TYPE_CHECKING, Any

from lseg_toolkit.exceptions import InstrumentNotFoundError
from lseg_toolkit.timeseries import constants
from lseg_toolkit.timeseries.enums import AssetClass
from lseg_toolkit.timeseries.storage import get_data_shape

if TYPE_CHECKING:
    import psycopg


class InstrumentRegistry:
    """Resolve aliases, asset classes and provider RICs from market constants."""

    def __init__(self) -> None:
        self._provider_rics: dict[str, str] = {}
        self._ric_to_asset_class: dict[str, AssetClass] = {}
        self._ric_patterns: list[tuple[re.Pattern, AssetClass]] = []
        self._build_registry()
        self._known_instruments = set(self._ric_to_asset_class)

    def _build_registry(self) -> None:
        """Build the set of known instruments from constants."""

        def register(alias: str, provider: str, asset: AssetClass) -> None:
            if alias != provider:
                self._provider_rics[alias] = provider
            self._ric_to_asset_class[alias] = self._ric_to_asset_class[provider] = asset

        for aliases, asset in (
            (constants.EQUITY_INDEX_RICS, AssetClass.EQUITY_INDEX),
            (constants.VOLATILITY_INDEX_RICS, AssetClass.EQUITY_INDEX),
            (constants.FX_SPOT_RICS, AssetClass.FX_SPOT),
            (constants.BENCHMARK_FIXINGS, AssetClass.FIXING),
        ):
            for alias, ric in aliases.items():
                register(alias, ric, asset)

        # Reserve HSI for the cash index, as in the scheduler universes.
        stir = {
            **constants.STIR_CME_TO_LSEG,
            **{
                k: v.removesuffix("c1")
                for k, v in constants.STIR_FUTURES_RICS.items()
                if v.endswith("c1")
            },
        }
        for aliases, asset in (
            (constants.TREASURY_FUTURES_MAPPING, AssetClass.BOND_FUTURES),
            (constants.EUROPEAN_FUTURES_MAPPING, AssetClass.BOND_FUTURES),
            (constants.ASIAN_BOND_FUTURES_MAPPING, AssetClass.BOND_FUTURES),
            (constants.INDEX_FUTURES_MAPPING, AssetClass.INDEX_FUTURES),
            (constants.FX_FUTURES_MAPPING, AssetClass.FX_FUTURES),
            (constants.COMMODITY_FUTURES_MAPPING, AssetClass.COMMODITY_FUTURES),
            (stir, AssetClass.STIR_FUTURES),
        ):
            for alias, root in aliases.items():
                register("HSI_FUT" if alias == "HSI" else alias, f"{root}c1", asset)
                for number in range(1, 100):
                    ric = f"{root}c{number}"
                    register(ric, ric, asset)

        for rank in range(1, 100):
            register(f"FF_CONTINUOUS_{rank}", f"FFc{rank}", AssetClass.STIR_FUTURES)

        def series(pattern: str, tenors: list[str], asset: AssetClass) -> None:
            for tenor in tenors:
                ric = pattern.format(tenor)
                register(ric, ric, asset)

        for tenor in constants.EUR_OIS_TENORS:
            register(f"EUREST{tenor}", constants.get_eur_ois_ric(tenor), AssetClass.OIS)
        for ccy in constants.G7_OIS_CURRENCIES:
            series(ccy + "{}OIS=", constants.G7_OIS_TENORS, AssetClass.OIS)
        for ccy in constants.G7_IRS_CURRENCIES:
            if ccy != "GBP":
                series(ccy + "IRS{}=", constants.G7_IRS_TENORS, AssetClass.IRS)

        for pattern, tenors, asset in (
            ("USD{}OIS=", constants.USD_OIS_TENORS, AssetClass.OIS),
            ("GBP{}OIS=", constants.GBP_OIS_TENORS, AssetClass.OIS),
            ("EURIRS{}=", constants.EUR_IRS_TENORS, AssetClass.IRS),
            ("USDIRS{}=", constants.USD_IRS_TENORS, AssetClass.IRS),
            ("GBPSB6L{}=", constants.GBP_IRS_TENORS, AssetClass.IRS),
            ("USD{}D=", constants.USD_DEPOSIT_TENORS, AssetClass.DEPOSIT),
        ):
            series(pattern, tenors, asset)

        fra_tenors = {
            "USD": constants.USD_FRA_TENORS,
            "EUR": constants.EUR_FRA_TENORS,
            "GBP": constants.GBP_FRA_TENORS,
        }
        for ccy in constants.FRA_CURRENCIES:
            series(
                ccy + "{}F=", fra_tenors.get(ccy, constants.FRA_TENORS), AssetClass.FRA
            )

        for ric in constants.USD_REPO_RICS.values():
            register(ric, ric, AssetClass.REPO)
        for country, tenor_rics in constants.SOVEREIGN_YIELD_RICS.items():
            for ric in tenor_rics.values():
                register(ric, ric, AssetClass.GOVT_YIELD)
                if country == "US":
                    rrps = ric.replace("=RR", "=RRPS")
                    register(rrps, rrps, AssetClass.GOVT_YIELD)

        for ric in (
            *constants.SOFR_FIXING_RICS.values(),
            *constants.EURIBOR_RICS.values(),
        ):
            register(ric, ric, AssetClass.FIXING)

        # Build regex patterns for flexible matching
        self._ric_patterns = [
            # Continuous futures: {root}c{rank}
            (re.compile(r"^[A-Z]{1,4}c[1-9]\d?$"), AssetClass.BOND_FUTURES),
            # OIS: {CCY}{tenor}OIS=
            (re.compile(r"^[A-Z]{3}[0-9]+[YM]OIS=$"), AssetClass.OIS),
            # IRS: {CCY}IRS{tenor}= or GBPSB6L{tenor}=
            (re.compile(r"^[A-Z]{3}IRS[0-9]+[YM]=$"), AssetClass.IRS),
            (re.compile(r"^GBPSB6L[0-9]+[YM]=$"), AssetClass.IRS),
            # FRA: {CCY}{tenor}F=
            (re.compile(r"^[A-Z]{3}[0-9]+X[0-9]+F=$"), AssetClass.FRA),
            # Govt Yield: {CC}{tenor}T=RR or =RRPS
            (re.compile(r"^[A-Z]{2}[0-9]+[YM]T=RR(PS)?$"), AssetClass.GOVT_YIELD),
            # FX Spot: {CCY}= or {CCYCCY}=
            (re.compile(r"^[A-Z]{3}=$"), AssetClass.FX_SPOT),
            (re.compile(r"^[A-Z]{6}=$"), AssetClass.FX_SPOT),
        ]

    @property
    def known_instruments(self) -> set[str]:
        """Set of all known instrument symbols/RICs."""
        return self._known_instruments

    def is_valid(self, ric: str) -> bool:
        """Check exact names and accepted provider patterns."""
        return ric in self.known_instruments or any(
            pattern.match(ric) for pattern, _ in self._ric_patterns
        )

    def validate(self, ric: str) -> None:
        """
        Validate a RIC against the known instrument set.

        Raises:
            InstrumentNotFoundError: If RIC is not in known set.
        """
        if not self.is_valid(ric):
            raise InstrumentNotFoundError(
                f"Unknown instrument: {ric}. "
                f"RIC must be in the known instrument set from constants.py"
            )

    def get_asset_class(self, ric: str) -> AssetClass | None:
        """Infer asset class from RIC."""
        if asset := self._ric_to_asset_class.get(ric):
            return asset
        for pattern, asset_class in self._ric_patterns:
            if pattern.match(ric):
                return asset_class

        return None

    def provider_ric(self, symbol: str) -> str:
        return self._provider_rics.get(symbol, symbol)

    def register_instrument(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        symbol: str,
        ric: str | None = None,
        *,
        validate: bool = True,
    ) -> int:
        """
        Register an instrument in the database.

        Args:
            conn: Database connection.
            symbol: Symbol to register.
            ric: Optional override for the canonical provider RIC.
            validate: Validate the symbol if the caller has not already done so.

        Returns:
            Instrument ID.

        Raises:
            InstrumentNotFoundError: If symbol is not in known set.
        """
        # Keep registration routed through the public cache storage binding.
        from .cache import save_instrument

        if validate:
            self.validate(symbol)

        ric = ric or self.provider_ric(symbol)
        asset_class = self.get_asset_class(symbol) or AssetClass.EQUITY
        data_shape = get_data_shape(asset_class)

        return save_instrument(
            conn=conn,
            symbol=symbol,
            name=symbol,
            asset_class=asset_class,
            lseg_ric=ric,
            data_shape=data_shape,
        )


@cache
def get_registry() -> InstrumentRegistry:
    """Get the instrument registry singleton."""
    return InstrumentRegistry()
