"""
Constants for the timeseries module.

Contains CME→LSEG symbol mappings, instrument specifications, and RIC patterns.
"""

from __future__ import annotations

from lseg_toolkit.timeseries.enums import Granularity

# =============================================================================
# CME → LSEG Symbol Mapping
# =============================================================================

# US Treasury Futures: CME symbol → LSEG RIC root
TREASURY_FUTURES_MAPPING: dict[str, str] = {
    "ZT": "TU",  # 2-Year T-Note
    "Z3N": "Z3N",  # 3-Year T-Note
    "ZF": "FV",  # 5-Year T-Note
    "ZN": "TY",  # 10-Year T-Note
    "TN": "TN",  # Ultra 10-Year
    "TWE": "TWE",  # 20-Year T-Bond
    "ZB": "US",  # 30-Year T-Bond
    "UB": "UB",  # Ultra 30-Year
}

# European Bond Futures
EUROPEAN_FUTURES_MAPPING: dict[str, str] = {
    "FGBL": "FGBL",  # Euro-Bund 10Y
    "FGBM": "FGBM",  # Euro-Bobl 5Y
    "FGBS": "FGBS",  # Euro-Schatz 2Y
    "FGBX": "FGBX",  # Euro-Buxl 30Y
    "FLG": "FLG",  # UK Long Gilt
}

# FX Futures: CME symbol → LSEG RIC root
FX_FUTURES_MAPPING: dict[str, str] = {
    "6E": "URO",  # Euro FX
    "6B": "BP",  # British Pound
    "6J": "JY",  # Japanese Yen
    "6A": "AD",  # Australian Dollar
    "6C": "CD",  # Canadian Dollar
    "6S": "SF",  # Swiss Franc
}

# Stock Index Futures (Validated 2026-01-07)
INDEX_FUTURES_MAPPING: dict[str, str] = {
    "ES": "ES",  # E-mini S&P 500
    "NQ": "NQ",  # E-mini Nasdaq-100
    "RTY": "RTY",  # E-mini Russell 2000
    "YM": "YM",  # E-mini Dow
    "VX": "VX",  # VIX Futures
    "SXF": "SXF",  # S&P/TSX 60
    "FESX": "STXE",  # Euro Stoxx 50
    "FXXP": "FXXP",  # STOXX Europe 600
    "FDAX": "FDX",  # DAX
    "FCE": "FCE",  # CAC 40
    "Z": "FFI",  # FTSE 100
    "FMIB": "FMIB",  # FTSE MIB (Italy)
    "FSMI": "FSMI",  # SMI (Swiss)
    "FTI": "AEX",  # AEX (Dutch)
    # Asian
    "JNI": "JNI",  # Nikkei 225 (Osaka)
    "NIY": "NIY",  # Nikkei 225 (CME Yen)
    "HSI": "HSI",  # Hang Seng
    "HCEI": "HCEI",  # Hang Seng China Enterprises
    "KS": "KS",  # KOSPI 200
    "TX": "TX",  # TAIEX (Taiwan)
    "YAP": "YAP",  # ASX 200 Mini (Australia)
    "SSN": "SSN",  # SGX Nifty (India)
    # Latin America
    "IND": "IND",  # Bovespa (Brazil)
    "WSP": "WSP",  # Mini Bovespa (Brazil)
    "IPC": "IPC",  # IPC Mexico
}

# Bond Futures - Asian (Validated 2026-01-06)
ASIAN_BOND_FUTURES_MAPPING: dict[str, str] = {
    "JGB": "JGB",  # 10Y JGB (Japan)
}

# Commodity Futures (Validated 2026-01-06)
COMMODITY_FUTURES_MAPPING: dict[str, str] = {
    # Energy
    "CL": "CL",  # WTI Crude
    "BRN": "LCO",  # Brent Crude
    "NG": "NG",  # Natural Gas
    "RB": "RB",  # RBOB Gasoline
    "HO": "HO",  # Heating Oil
    "LGO": "LGO",  # Gasoil ICE
    # Metals
    "GC": "GC",  # Gold
    "SI": "SI",  # Silver
    "HG": "HG",  # Copper
    "PL": "PL",  # Platinum
    "PA": "PA",  # Palladium
    # Grains
    "ZC": "C",  # Corn
    "ZW": "W",  # Wheat (SRW)
    "ZS": "S",  # Soybeans
    "ZL": "BO",  # Soybean Oil
    "ZM": "SM",  # Soybean Meal
    "KE": "KW",  # KC HRW Wheat
    # Softs
    "KC": "KC",  # Coffee
    "SB": "SB",  # Sugar
    "CC": "CC",  # Cocoa
    "CT": "CT",  # Cotton
    # Livestock
    "LE": "LC",  # Live Cattle
    "GF": "FC",  # Feeder Cattle
    "HE": "LH",  # Lean Hogs
}

# All futures mappings combined
ALL_FUTURES_MAPPING: dict[str, str] = {
    **TREASURY_FUTURES_MAPPING,
    **EUROPEAN_FUTURES_MAPPING,
    **ASIAN_BOND_FUTURES_MAPPING,
    **FX_FUTURES_MAPPING,
    **INDEX_FUTURES_MAPPING,
    **COMMODITY_FUTURES_MAPPING,
}

# Reverse mapping: LSEG RIC root → CME symbol
LSEG_TO_CME_MAPPING: dict[str, str] = {v: k for k, v in ALL_FUTURES_MAPPING.items()}


# =============================================================================
# Equity Index (Spot) RICs (Validated 2026-01-07)
# =============================================================================

EQUITY_INDEX_RICS: dict[str, str] = {
    # US Indices
    "SPX": ".SPX",  # S&P 500
    "NDX": ".NDX",  # Nasdaq 100
    "DJI": ".DJI",  # Dow Jones Industrial
    "RUT": ".RUT",  # Russell 2000
    "RUI": ".RUI",  # Russell 1000
    "RUA": ".RUA",  # Russell 3000
    "IXIC": ".IXIC",  # Nasdaq Composite
    "SP400": ".SP400",  # S&P MidCap 400
    # Canadian
    "SPTSE": ".SPTSE",  # S&P/TSX Composite (old)
    "GSPTSE": ".GSPTSE",  # S&P/TSX Composite
    # European
    "FTSE": ".FTSE",  # FTSE 100
    "GDAXI": ".GDAXI",  # DAX
    "FCHI": ".FCHI",  # CAC 40
    "FTMIB": ".FTMIB",  # FTSE MIB
    "AEX": ".AEX",  # AEX
    "IBEX": ".IBEX",  # IBEX 35
    "STOXX": ".STOXX",  # STOXX Europe 600
    "STOXX50E": ".STOXX50E",  # Euro STOXX 50
    # Asian
    "N225": ".N225",  # Nikkei 225
    "TOPX": ".TOPX",  # TOPIX
    "CSI300": ".CSI000300",  # CSI 300
    "HSI": ".HSI",  # Hang Seng
    "KS11": ".KS11",  # KOSPI
    "AXJO": ".AXJO",  # ASX 200
    # Latin American
    "BVSP": ".BVSP",  # Bovespa
    "MXX": ".MXX",  # IPC Mexico
    "SPIPSA": ".SPIPSA",  # S&P IPSA Chile
    "MERV": ".MERV",  # MERVAL Argentina
    "IBC": ".IBC",  # IBC Venezuela
    "COLCAP": ".COLCAP",  # COLCAP Colombia
    # Other
    "NSEI": ".NSEI",  # Nifty 50
    "SPCY": ".SPCY",  # S&P Emerging Markets
    "MSCIWLD": ".dMIWD00000PUS",  # MSCI World USD
}

# Volatility Indices (Validated 2026-01-07)
VOLATILITY_INDEX_RICS: dict[str, str] = {
    "VIX": ".VIX",  # CBOE VIX (S&P 500)
    "VXD": ".VXD",  # VXD (Dow Jones)
    "VVIX": ".VVIX",  # VVIX (VIX of VIX)
    "VIX9D": ".VIX9D",  # VIX 9-Day
    "VIX3M": ".VIX3M",  # VIX 3-Month
    "VIX6M": ".VIX6M",  # VIX 6-Month
    "VIX1Y": ".VIX1Y",  # VIX 1-Year
    "V2TX": ".V2TX",  # VSTOXX (European)
}


# =============================================================================
# FX Spot RIC Patterns
# =============================================================================

FX_SPOT_RICS: dict[str, str] = {
    "EURUSD": "EUR=",
    "GBPUSD": "GBP=",
    "USDJPY": "JPY=",
    "USDCHF": "CHF=",
    "AUDUSD": "AUD=",
    "USDCAD": "CAD=",
    "NZDUSD": "NZD=",
    "EURGBP": "EURGBP=",
    "EURJPY": "EURJPY=",
    "EURCHF": "EURCHF=",
    "GBPJPY": "GBPJPY=",
}


# =============================================================================
# OIS Tenors
# =============================================================================


def _months(*months: int) -> list[str]:
    return [f"{month}M" for month in months]


def _years(*years: int) -> list[str]:
    return [f"{year}Y" for year in years]


def _tenor_rics(prefix: str, tenors: list[str], suffix: str) -> dict[str, str]:
    return {tenor: f"{prefix}{tenor}{suffix}" for tenor in tenors}


USD_OIS_TENORS: list[str] = [
    *_months(1, 2, 3, 4, 5, 6, 9),
    "1Y",
    "18M",
    *_years(*range(2, 11), 12, 15, 20, 25, 30),
]


# OIS RIC pattern: USD{tenor}OIS=
# Validated: All tenors work with bare = pattern for both snapshot and history
# Contributor suffixes (=TREU, =ICAP) return "Access Denied"
# Alternative USDSOFR{tenor}= pattern does not exist
def get_ois_ric(currency: str, tenor: str) -> str:
    """Get OIS RIC for currency and tenor."""
    return f"{currency}{tenor}OIS="


# EUR ESTR-linked OIS — uses EUREST{tenor}= (NOT EUR{tenor}OIS=, which fails)
# Validated 2026-04-25: bare RIC uses '1Y' rather than '12M'; 1W is unavailable
# across bare and =TREU/=ICAP/=TRDL contributor variants (entitlement-gated).
EUR_OIS_TENORS: list[str] = ["1M", "2M", "3M", "6M", "9M", "1Y", "18M", "2Y"]


def get_eur_ois_ric(tenor: str) -> str:
    """Get EUR ESTR-OIS RIC for tenor."""
    return f"EUREST{tenor}="


# Validated fields for OIS rates
USD_OIS_FIELDS: list[str] = [
    "BID",
    "ASK",
    "HST_CLOSE",
    "PRIMACT_1",  # Primary rate value
]

USD_OIS_META_FIELDS: list[str] = [
    "VALUE_TS1",
    "VALUE_DT1",
    "CF_NAME",
    "DSPLY_NAME",
    "CURRENCY",
    "CF_CURR",
]

# SOFR Fixing RICs (validated)
SOFR_FIXING_RICS: dict[str, str] = {
    "DAILY": "USDSOFR=",  # Daily SOFR fixing - WORKS
    "30D_AVG": "SOFR1MAVG=",  # 30-day compounded SOFR - WORKS
}

SOFR_FIXING_FIELDS: list[str] = [
    "PRIMACT_1",  # Fixing rate value
    "VALUE_DT1",
    "VALUE_TS1",
]


# =============================================================================
# Treasury Repo Rates (Validated 2026-01-06)
# =============================================================================

# Validated: ON, 1W, 2W, 3W, 1M, 2M, 3M, 6M all work
# Not available: 9M, 12M
USD_REPO_RICS: dict[str, str] = _tenor_rics(
    "US", ["ON", "1W", "2W", "3W", "1M", "2M", "3M", "6M"], "RP="
)

USD_REPO_FIELDS: list[str] = [
    "BID",
    "ASK",
    "PRIMACT_1",
    "HST_CLOSE",
    "VALUE_DT1",
    "VALUE_TS1",
    "CF_NAME",
    "DSPLY_NAME",
]


def get_repo_ric(tenor: str) -> str:
    """Get Treasury repo RIC for tenor."""
    return USD_REPO_RICS.get(tenor, f"US{tenor}RP=")


# =============================================================================
# STIR Futures (Short-Term Interest Rate) - Validated 2026-01-06
# =============================================================================

# CME futures month codes (Jan=F, Feb=G, ... Dec=Z)
FUTURES_MONTH_CODES: str = "FGHJKMNQUVXZ"

# Month code to month number mapping
FUTURES_MONTH_TO_INT: dict[str, int] = {
    code: i + 1 for i, code in enumerate(FUTURES_MONTH_CODES)
}

# Quarterly month codes (Mar, Jun, Sep, Dec) - used by most STIR futures
QUARTERLY_MONTH_CODES: str = "HMUZ"

# CME Symbol → LSEG RIC Mapping:
#   SR3 (3-Mo SOFR) → SRA
#   SR1 (1-Mo SOFR) → SOFR (access denied, may need permissions)
#   ZQ (Fed Funds)  → FF

STIR_FUTURES_RICS: dict[str, str] = {
    # USD SOFR
    "SOFR_3M": "SRAc1",  # 3-Month SOFR continuous (CME SR3 → LSEG SRA)
    "SOFR_3M_CHAIN": "0#SRA:",  # 3-Month SOFR contract chain
    "SOFR_1M": "SOFRc1",  # CME SR1 continuous (access denied)
    "SOFR_1M_CHAIN": "0#SOFR:",  # 1-Month SOFR contract chain (snapshot only)
    # Fed Funds
    "FF": "FFc1",  # 30-Day Fed Funds continuous (CME ZQ → LSEG FF)
    "FF_CONTINUOUS": "FFc1",  # Canonical internal symbol for stored FF continuous
    "FF_CHAIN": "0#FF:",  # Fed Funds contract chain
    # EUR Euribor
    "EURIBOR_3M": "FEIc1",  # 3-Month Euribor continuous
    "EURIBOR_CHAIN": "0#FEI:",  # Euribor contract chain
    # GBP SONIA
    "SONIA": "SONc1",  # SONIA continuous
}

# CME to LSEG STIR symbol mapping
STIR_CME_TO_LSEG: dict[str, str] = {
    "SR3": "SRA",  # 3-Month SOFR
    "SR1": "SOFR",  # 1-Month SOFR (may need permissions)
    "ZQ": "FF",  # 30-Day Fed Funds
}


# =============================================================================
# US Treasury Yield Curve
# =============================================================================

UST_YIELD_TENORS: list[str] = [
    *_months(1, 2, 3, 4, 6),
    *_years(1, 2, 3, 5, 7, 10, 20, 30),
]


# Treasury yield RIC pattern: US{tenor}T=RRPS
# Validated: All tenors work with =RRPS for both snapshot and history
# Alternative =X works but has fewer fields (no MID_YLD_1, no risk metrics)
def get_treasury_yield_ric(tenor: str) -> str:
    """Get US Treasury yield RIC for tenor."""
    return f"US{tenor}T=RRPS"


# Validated fields for Treasury yields (=RRPS pattern)
UST_YIELD_FIELDS: list[str] = [
    "BID",
    "ASK",
    "HIGH_1",
    "LOW_1",
    "OPEN_PRC",
    "HST_CLOSE",
    "PRIMACT_1",
    "MID_YLD_1",  # Primary yield field
    "SEC_YLD_1",
    "B_YLD_1",
    "A_YLD_1",
    "OPEN_YLD",
    "HIGH_YLD",
    "LOW_YLD",
]

UST_YIELD_RISK_FIELDS: list[str] = [
    "MOD_DURTN",
    "BPV",
    "DURATION",
    "CONVEXITY",
]

UST_YIELD_META_FIELDS: list[str] = [
    "VALUE_TS1",
    "VALUE_DT1",
    "CF_NAME",
    "DSPLY_NAME",
    "CURRENCY",
]


# =============================================================================
# FRA Patterns
# =============================================================================

_THREE_MONTH_FRAS = [f"{i}X{i + 3}" for i in range(1, 7)]
USD_FRA_TENORS: list[str] = [*_THREE_MONTH_FRAS, "1X7", "2X8", "3X9"]


# FRA RIC pattern: USD{tenor}F=
def get_fra_ric(currency: str, tenor: str) -> str:
    """Get FRA RIC for currency and tenor (e.g., '3X6')."""
    return f"{currency}{tenor}F="


# =============================================================================
# Deposit Rates
# =============================================================================

USD_DEPOSIT_TENORS: list[str] = ["ON", "TN", "SW", *_months(1, 3, 6, 9), "1Y"]


# Deposit RIC pattern: USD{tenor}D=
def get_deposit_ric(currency: str, tenor: str) -> str:
    """Get deposit rate RIC for currency and tenor."""
    return f"{currency}{tenor}D="


# =============================================================================
# LSEG API Intervals
# =============================================================================

# Valid interval strings for rd.get_history()
VALID_INTERVALS: list[str] = [interval.value for interval in Granularity]

# Intraday data retention (verified 2026-01-13: 365 days for 5min/hourly)
INTRADAY_RETENTION_DAYS: int = 365


# =============================================================================
# LSEG Field Mappings
# =============================================================================

# Standard OHLCV fields for futures
FUTURES_OHLCV_FIELDS: list[str] = [
    "OPEN_PRC",  # Open
    "HIGH_1",  # High
    "LOW_1",  # Low
    "TRDPRC_1",  # Last/Close
    "SETTLE",  # Settlement price
    "ACVOL_UNS",  # Volume
    "OPINT_1",  # Open interest
]

# FX spot fields
FX_SPOT_FIELDS: list[str] = [
    "BID",
    "ASK",
    "BID_HIGH_1",
    "BID_LOW_1",
]

# Column name normalization: LSEG OHLCV → Standard
OHLCV_COLUMN_MAPPING: dict[str, str] = {
    "OPEN_PRC": "open",
    "HIGH_1": "high",
    "LOW_1": "low",
    "TRDPRC_1": "close",
    "SETTLE": "settle",
    "ACVOL_UNS": "volume",
    "OPINT_1": "open_interest",
}

# Column name normalization: LSEG quote fields → Standard
QUOTE_COLUMN_MAPPING: dict[str, str] = {
    "BID": "bid",
    "ASK": "ask",
    "MID_PRICE": "mid",
    "OPEN_BID": "open_bid",
    "BID_HIGH_1": "bid_high",
    "BID_LOW_1": "bid_low",
    "OPEN_ASK": "open_ask",
    "ASK_HIGH_1": "ask_high",
    "ASK_LOW_1": "ask_low",
    "FWD_POINTS": "forward_points",
}

# Column name normalization: LSEG rate fields → Standard
RATE_COLUMN_MAPPING: dict[str, str] = {
    "BID": "bid",
    "ASK": "ask",
    # Source priority for rate, matching storage.FieldMapper.
    "PRIMACT_1": "rate",
    "MID_PRICE": "rate",
    "HST_CLOSE": "rate",
    "OPEN_BID": "open_rate",
    "BID_HIGH_1": "high_rate",
    "BID_LOW_1": "low_rate",
    "GV1_RATE": "rate_2",
}

# Column name normalization: LSEG bond/yield fields → Standard
BOND_COLUMN_MAPPING: dict[str, str] = {
    "BID": "bid",
    "ASK": "ask",
    "MID_PRICE": "price",
    "CLEAN_PRC": "price",
    "OPEN_PRC": "open_price",
    "MID_YLD_1": "yield",
    "B_YLD_1": "yield_bid",
    "A_YLD_1": "yield_ask",
    "OPEN_YLD": "open_yield",
    "HIGH_YLD": "yield_high",
    "LOW_YLD": "yield_low",
    "DIRTY_PRC": "dirty_price",
    "ACCR_INT": "accrued_interest",
    "MOD_DURTN": "mod_duration",
    "MAC_DURTN": "mac_duration",
    "CONVEXITY": "convexity",
    "BPV": "dv01",
    "ZSPREAD": "z_spread",
    "OAS_BID": "oas",
}

# Backwards-compatible alias for OHLCV normalization.
COLUMN_MAPPING: dict[str, str] = OHLCV_COLUMN_MAPPING


# =============================================================================
# EUR Interest Rate Swaps (Validated 2026-01-06)
# =============================================================================

# Pattern: EURIRS{tenor}=
# Note: Short-end (< 1Y) not available - use EURIBOR for short rates
_LONG_CURVE = _years(*range(1, 11), 12, 15, 20, 25, 30, 40, 50)
EUR_IRS_TENORS: list[str] = _LONG_CURVE.copy()


def get_eur_irs_ric(tenor: str) -> str:
    """Get EUR IRS RIC for tenor."""
    return get_g7_irs_ric("EUR", tenor)


EUR_IRS_FIELDS: list[str] = USD_OIS_FIELDS.copy()


# =============================================================================
# EUR Benchmark Rates (Validated 2026-01-06)
# =============================================================================

# ESTR Fixing
ESTR_FIXING_RIC: str = "EUROSTR="

ESTR_FIELDS: list[str] = [
    "PRIMACT_1",
    "VALUE_DT1",
    "VALUE_TS1",
    "DSPLY_NAME",
]


# =============================================================================
# EURIBOR Fixings (Validated 2026-01-06)
# =============================================================================

# Pattern: EURIBOR{tenor}D=
# Note: 1W not available
EURIBOR_RICS: dict[str, str] = {
    **_tenor_rics("EURIBOR", _months(1, 3, 6), "D="),
    "12M": "EURIBOR1YD=",
}

EURIBOR_FIELDS: list[str] = ESTR_FIELDS.copy()


# =============================================================================
# Sovereign Yield Curves (Validated 2026-01-06)
# =============================================================================

# US history requires RRPS. Other curves use RR, with country-specific gaps.
_EURO_TENORS = ["1M", "3M", "6M", "9M", *_years(*range(1, 11), 15, 20, 25, 30)]
_SOVEREIGN_TENORS = {
    "US": UST_YIELD_TENORS,
    "DE": _EURO_TENORS,
    "GB": ["1M", "3M", "6M", *_LONG_CURVE],
    "FR": [*_EURO_TENORS, "50Y"],
    "IT": [*_EURO_TENORS, "50Y"],
    "CA": ["1M", "2M", "3M", "6M", *_years(1, 2, 3, 4, 5, 7, 10, 20, 30)],
    "JP": [],  # Requires the JGB data package
    "ES": _EURO_TENORS,
    "NL": ["1M", "3M", "6M", *_years(*range(2, 11), 15, 20, 25, 30)],
    "BE": ["3M", "6M", "9M", *_years(*range(1, 11), 15, 20, 30, 50)],
    "AT": ["3M", "6M", *_years(*range(1, 11), 15, 20, 25, 30, 40, 50)],
    "CH": ["1M", "2M", "3M", "6M", *_years(*range(1, 11), 15, 20, 30, 40)],
    "AU": _years(*range(1, 11), 12, 15, 20, 30),
}

SOVEREIGN_YIELD_RICS: dict[str, dict[str, str]] = {
    country: _tenor_rics(country, tenors, "T=RRPS" if country == "US" else "T=RR")
    for country, tenors in _SOVEREIGN_TENORS.items()
}

# For backwards compatibility - German Bund
DE_YIELD_TENORS: list[str] = list(SOVEREIGN_YIELD_RICS["DE"])


def get_de_yield_ric(tenor: str) -> str:
    """Get German Bund yield RIC for tenor."""
    return get_sovereign_yield_ric("DE", tenor)


def get_sovereign_yield_ric(country_code: str, tenor: str) -> str:
    """Get sovereign yield RIC for any supported country and tenor."""
    return SOVEREIGN_YIELD_RICS.get(country_code, {}).get(
        tenor, f"{country_code}{tenor}T=RR"
    )


def get_sovereign_tenors(country_code: str) -> list[str]:
    """Get available tenors for a country's sovereign yield curve."""
    return list(SOVEREIGN_YIELD_RICS.get(country_code, {}))


SOVEREIGN_YIELD_FIELDS: list[str] = [
    "BID",
    "ASK",
    "HIGH_1",
    "LOW_1",
    "HST_CLOSE",
    "PRIMACT_1",
    "MID_YLD_1",
]


# =============================================================================
# EUR FRAs (Validated 2026-01-06)
# =============================================================================

# Pattern: EUR{tenor}F=
EUR_FRA_TENORS: list[str] = [*_THREE_MONTH_FRAS, "6X12", "9X12"]


# =============================================================================
# GBP OIS (SONIA-based) - Validated 2026-01-06
# =============================================================================

# Pattern: GBP{tenor}OIS=
# Note: GBP OIS works with bare = pattern (unlike EUR which needs IRS)
GBP_OIS_TENORS: list[str] = [
    *_months(1, 2, 3, 6, 9),
    *_years(1, 2, 3, 5, 7, 10, 15, 20, 30),
]


def get_gbp_ois_ric(tenor: str) -> str:
    """Get GBP OIS RIC for tenor."""
    return get_ois_ric("GBP", tenor)


GBP_OIS_FIELDS: list[str] = USD_OIS_FIELDS.copy()


# =============================================================================
# UK Gilt Yields (Validated 2026-01-06)
# =============================================================================

# Pattern: GB{tenor}T=RR - Full curve (9 tenors)
GB_YIELD_TENORS: list[str] = list(SOVEREIGN_YIELD_RICS["GB"])


def get_gb_yield_ric(tenor: str) -> str:
    """Get UK Gilt yield RIC for tenor."""
    return get_sovereign_yield_ric("GB", tenor)


# =============================================================================
# GBP FRAs (Validated 2026-01-06)
# =============================================================================

# Pattern: GBP{tenor}F=
GBP_FRA_TENORS: list[str] = EUR_FRA_TENORS.copy()


# =============================================================================
# Eurozone Sovereign Yields (Validated 2026-01-06)
# =============================================================================

# Pattern: {cc}{tenor}T=RR (all countries use same pattern)
EZ_YIELD_TENORS: list[str] = ["2Y", "5Y", "10Y", "30Y"]

EZ_YIELD_COUNTRIES: dict[str, str] = {
    "DE": "Germany (Bunds)",
    "FR": "France (OATs)",
    "IT": "Italy (BTPs)",
    "ES": "Spain (Bonos)",
    "NL": "Netherlands",
    "BE": "Belgium",
    "AT": "Austria",
    "PT": "Portugal",
    "IE": "Ireland",
    "GR": "Greece",
    "FI": "Finland",
}


def get_ez_yield_ric(country_code: str, tenor: str) -> str:
    """Get Eurozone sovereign yield RIC for country and tenor."""
    return f"{country_code}{tenor}T=RR"


EZ_YIELD_FIELDS: list[str] = SOVEREIGN_YIELD_FIELDS.copy()


# =============================================================================
# G7+ OIS Curves (Validated 2026-01-06)
# =============================================================================

# Pattern: {ccy}{tenor}OIS= works for all major currencies
G7_OIS_CURRENCIES: list[str] = ["USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD"]

G7_OIS_TENORS: list[str] = ["1M", "3M", "6M", "1Y", "2Y", "5Y", "10Y", "30Y"]


def get_g7_ois_ric(currency: str, tenor: str) -> str:
    """Get OIS RIC for any G7 currency and tenor."""
    return get_ois_ric(currency, tenor)


# =============================================================================
# G7+ IRS Curves (Validated 2026-01-06)
# =============================================================================

# Pattern: {ccy}IRS{tenor}= works for most currencies
# USD and EUR confirmed working. GBP uses different pattern: GBPSB6L{tenor}=
G7_IRS_CURRENCIES: list[str] = G7_OIS_CURRENCIES.copy()

G7_IRS_TENORS: list[str] = _years(1, 2, 3, 5, 7, 10, 15, 20, 30)


def get_g7_irs_ric(currency: str, tenor: str) -> str:
    """Get IRS RIC for G7 currency and tenor.

    Note: GBP uses a different pattern - use get_gbp_irs_ric() instead.
    """
    if currency == "GBP":
        return get_gbp_irs_ric(tenor)
    return f"{currency}IRS{tenor}="


# GBP IRS specific (GBPSB6L pattern confirmed 17/17)
# Pattern: GBPSB6L{tenor}= (GBP Swap vs 6-month SONIA)
GBP_IRS_TENORS: list[str] = _LONG_CURVE.copy()


def get_gbp_irs_ric(tenor: str) -> str:
    """Get GBP IRS RIC for tenor."""
    return f"GBPSB6L{tenor}="


# USD IRS specific (USDIRS pattern confirmed 10/10)
USD_IRS_TENORS: list[str] = _years(1, 2, 3, 4, 5, 7, 10, 15, 20, 30)


def get_usd_irs_ric(tenor: str) -> str:
    """Get USD IRS RIC for tenor."""
    return get_g7_irs_ric("USD", tenor)


# =============================================================================
# G7+ Government Yields (Validated 2026-01-06)
# =============================================================================

# Pattern: {cc}{tenor}T=RR works for all G7 countries
# See SOVEREIGN_YIELD_RICS for complete tenor coverage per country
G7_GOVT_YIELD_COUNTRIES: dict[str, str] = {
    "US": "United States (13 tenors: 1M-30Y)",
    "GB": "United Kingdom Gilts (9 tenors: 1Y-30Y)",
    "JP": "Japan JGBs (access_denied - requires JGB data package)",
    "DE": "Germany Bunds (9 tenors: 1Y-30Y)",
    "FR": "France OATs (9 tenors: 1Y-30Y)",
    "IT": "Italy BTPs (9 tenors: 1Y-30Y)",
    "ES": "Spain Bonos (4 tenors: 2Y-30Y)",
    "CA": "Canada (8 tenors: 1Y-30Y)",
    "CH": "Switzerland (4 tenors: 2Y-30Y)",
    "AU": "Australia (6 tenors: 2Y-30Y)",
    "NL": "Netherlands DSL (4 tenors: 2Y-30Y)",
    "BE": "Belgium OLO (4 tenors: 2Y-30Y)",
    "AT": "Austria (4 tenors: 2Y-30Y)",
}

# Standard benchmark tenors (minimum coverage)
G7_GOVT_YIELD_TENORS: list[str] = EZ_YIELD_TENORS.copy()


def get_govt_yield_ric(country_code: str, tenor: str) -> str:
    """Get government yield RIC for country and tenor.

    Uses SOVEREIGN_YIELD_RICS lookup first, falls back to pattern.
    """
    return get_sovereign_yield_ric(country_code, tenor)


# =============================================================================
# G7+ FRAs (Validated 2026-01-06)
# =============================================================================

# Pattern: {ccy}{tenor}F=
# Note: FRAs only available for USD, EUR, GBP, JPY
FRA_CURRENCIES: list[str] = ["USD", "EUR", "GBP", "JPY"]

FRA_TENORS: list[str] = ["1X4", "3X6", "6X9", "6X12"]


def get_g7_fra_ric(currency: str, tenor: str) -> str:
    """Get FRA RIC for currency and tenor."""
    return get_fra_ric(currency, tenor)


# =============================================================================
# G7+ Benchmark Rates (Validated 2026-01-06)
# =============================================================================

BENCHMARK_FIXINGS: dict[str, str] = {
    "SOFR": "USDSOFR=",  # USD SOFR fixing
    "ESTR": "EUROSTR=",  # EUR ESTR fixing
    "SARON": "SARON=",  # CHF SARON fixing
    "CORRA": "CORRA=",  # CAD CORRA fixing
    # Note: SONIA (SONIAOSR=) returns access_denied
    # Note: TONA (JPY) not found with standard RICs
}
