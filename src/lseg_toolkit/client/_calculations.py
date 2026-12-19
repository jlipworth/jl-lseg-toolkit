"""Shared snapshot normalization and financial calculations."""

import numpy as np
import pandas as pd

from ..constants import TWO_YEARS_DAYS

SECTOR = "TRBC Economic Sector Name"
RETURN_DAYS = {
    "1 Month Total Return": 30,
    "3 Month Total Return": 90,
    "6 Month Total Return": 180,
    "YTD Total Return": 0,
    "1 Year Total Return": 365,
    "2 Year Total Return": TWO_YEARS_DAYS,
    "3 Year Total Return": 365 * 3,
    "5 Year Total Return": 365 * 5,
}
ALIASES = {
    SECTOR: ("TRBC Economic Sector", "Sector"),
    "Dividend Yield": ("Dividend yield",),
    "Cash from Operating Activities": ("Operating Cash Flow",),
    "Capital Expenditures, Cumulative": ("Capital Expenditures",),
    "Enterprise Value To EBITDA (Daily Time Series Ratio)": (
        "Enterprise Value To EBITDA",
    ),
    "Price To Book Value Per Share (Daily Time Series Ratio)": (
        "Price To Book Value Per Share",
    ),
}
RATIOS = {
    "P/E NTM": ("Price Close", "Earnings Per Share - Mean"),
    "EV/EBITDA NTM": ("Enterprise Value", "EBITDA - Mean"),
    "Net Debt to EBITDA NTM": ("Net Debt", "EBITDA - Mean"),
    "P/FCF LTM": ("Company Market Cap", "Free Cash Flow"),
    "Net Debt % of EV": ("Net Debt", "Enterprise Value"),
}
NUMERIC_FIELDS = (
    "Price Close",
    "Company Market Cap",
    "Total Debt",
    "Cash and Short Term Investments",
    "Cash from Operating Activities",
    "Capital Expenditures, Cumulative",
    "P/E (Daily Time Series Ratio)",
    "Enterprise Value To EBITDA (Daily Time Series Ratio)",
    "Price To Book Value Per Share (Daily Time Series Ratio)",
    "Dividend Yield",
    "Price / Intrinsic Value",
    *RETURN_DAYS,
)
ESTIMATE_FIELDS = ("Earnings Per Share - Mean", "EBITDA - Mean")
DERIVED_FIELDS = ("Net Debt", "Enterprise Value", "Free Cash Flow", *RATIOS)


def normalized_sector(df: pd.DataFrame) -> pd.Series:
    """Coalesce sector aliases, leaving missing values available for enrichment."""
    sector = pd.Series(pd.NA, index=df.index, dtype="string")
    for name in (SECTOR, *ALIASES[SECTOR]):
        if name in df:
            values = df[name].astype("string").str.strip()
            sector = sector.fillna(values.mask(values.str.lower().isin(["", "nan"])))
    return sector


def numeric(values: pd.Series) -> pd.Series:
    """Parse historical string values and reject nonfinite and datetime inputs."""
    if pd.api.types.is_datetime64_any_dtype(values):
        return pd.Series(np.nan, index=values.index)
    numbers = pd.to_numeric(values, errors="coerce").astype(float)
    return numbers.where(np.isfinite(numbers))


def calculate_metrics(data: pd.DataFrame) -> pd.DataFrame:
    """Normalize SDK variants before arithmetic and exclude financials last."""
    df = data.copy()
    df[SECTOR] = normalized_sector(df)
    for name, aliases in ALIASES.items():
        for alias in aliases:
            if alias in df:
                values = df.pop(alias)
                if name != SECTOR:
                    df[name] = df[name].fillna(values) if name in df else values

    for col in (*NUMERIC_FIELDS, *ESTIMATE_FIELDS, *DERIVED_FIELDS):
        if col in df:
            df[col] = numeric(df[col])

    if "Total Debt" in df and "Cash and Short Term Investments" in df:
        df["Net Debt"] = df["Total Debt"] - df["Cash and Short Term Investments"]
    if "Company Market Cap" in df and "Net Debt" in df:
        df["Enterprise Value"] = df["Company Market Cap"] + df["Net Debt"]
    if (
        "Cash from Operating Activities" in df
        and "Capital Expenditures, Cumulative" in df
    ):
        df["Free Cash Flow"] = (
            df["Cash from Operating Activities"]
            - df["Capital Expenditures, Cumulative"].abs()
        )

    for ratio, (numerator, denominator) in RATIOS.items():
        if numerator in df and denominator in df:
            divisor = df[denominator]
            df[ratio] = df[numerator] / divisor.where(
                np.isfinite(divisor) & divisor.ne(0)
            )
            if ratio == "Net Debt % of EV":
                df[ratio] = (100 * df[ratio]).round(2)

    derived = [name for name in DERIVED_FIELDS if name in df]
    if derived:
        df[derived] = df[derived].replace([np.inf, -np.inf], np.nan)
        exclude_financial_metrics(df)
    return df


def exclude_financial_metrics(df: pd.DataFrame) -> None:
    """Mask debt and cash-flow metrics after resolving the company sector."""
    excluded = [name for name in DERIVED_FIELDS if name != "P/E NTM" and name in df]
    if excluded:
        df.loc[df[SECTOR].eq("Financials"), excluded] = np.nan
