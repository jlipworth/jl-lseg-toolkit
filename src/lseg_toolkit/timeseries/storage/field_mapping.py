"""
Field mapping from LSEG API field names to normalized storage columns.

This module provides the FieldMapper class which handles the translation
between LSEG's field names (TRDPRC_1, ACVOL_UNS, etc.) and our normalized
column names (close, volume, etc.) with fallback chains.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

from lseg_toolkit.exceptions import DataRetrievalError
from lseg_toolkit.timeseries.enums import DataShape

from .types import SHAPES


@dataclass
class FieldMapping:
    """Single field mapping with fallback chain."""

    target: str  # Our column name
    sources: list[str]  # LSEG field names (priority order)


class FieldMapper:
    """Registry of field mappings by data shape."""

    OHLCV = [
        FieldMapping("open", ["open", "OPEN_PRC"]),
        FieldMapping("high", ["high", "HIGH_1"]),
        FieldMapping("low", ["low", "LOW_1"]),
        FieldMapping(
            "close",
            ["close", "TRDPRC_1", "mid", "MID_PRICE", "last", "settle", "SETTLE"],
        ),
        FieldMapping("volume", ["volume", "ACVOL_UNS"]),
        FieldMapping("settle", ["settle", "SETTLE"]),
        FieldMapping("open_interest", ["open_interest", "OPINT_1"]),
        FieldMapping("bid", ["bid", "BID"]),
        FieldMapping("ask", ["ask", "ASK"]),
        FieldMapping("mid", ["mid", "MID_PRICE"]),
        FieldMapping("implied_rate", ["implied_rate", "IMP_YIELD"]),
        FieldMapping("session_date", ["session_date"]),
        FieldMapping("vwap", ["vwap", "VWAP"]),
    ]

    QUOTE = [
        FieldMapping("bid", ["bid", "BID"]),
        FieldMapping("ask", ["ask", "ASK"]),
        FieldMapping("mid", ["mid", "MID_PRICE"]),
        FieldMapping("open_bid", ["open_bid", "OPEN_BID"]),
        FieldMapping("bid_high", ["bid_high", "BID_HIGH_1"]),
        FieldMapping("bid_low", ["bid_low", "BID_LOW_1"]),
        FieldMapping("open_ask", ["open_ask", "OPEN_ASK"]),
        FieldMapping("ask_high", ["ask_high", "ASK_HIGH_1"]),
        FieldMapping("ask_low", ["ask_low", "ASK_LOW_1"]),
        FieldMapping("forward_points", ["forward_points", "FWD_POINTS"]),
    ]

    RATE = [
        FieldMapping("rate", ["rate", "PRIMACT_1", "MID_PRICE", "HST_CLOSE"]),
        FieldMapping("bid", ["bid", "BID"]),
        FieldMapping("ask", ["ask", "ASK"]),
        FieldMapping("open_rate", ["open_rate"]),
        FieldMapping("open_bid", ["open_bid", "OPEN_BID"]),
        FieldMapping("open_ask", ["open_ask", "OPEN_ASK"]),
        FieldMapping("high_rate", ["high_rate", "BID_HIGH_1"]),
        FieldMapping("low_rate", ["low_rate", "BID_LOW_1"]),
        FieldMapping("rate_2", ["rate_2", "GV1_RATE"]),
        FieldMapping("spread", ["spread"]),
    ]

    BOND = [
        FieldMapping(
            "price", ["price", "MID_PRICE", "CLEAN_PRC", "HST_CLOSE", "PRIMACT_1"]
        ),
        FieldMapping("bid", ["bid", "BID"]),
        FieldMapping("ask", ["ask", "ASK"]),
        FieldMapping("open_price", ["open_price", "MID_OPEN", "OPEN_PRC"]),
        FieldMapping("yield", ["yield", "MID_YLD_1"]),
        FieldMapping("yield_bid", ["yield_bid", "B_YLD_1"]),
        FieldMapping("yield_ask", ["yield_ask", "A_YLD_1"]),
        FieldMapping("open_yield", ["open_yield", "OPEN_YLD"]),
        FieldMapping("yield_high", ["yield_high", "HIGH_YLD"]),
        FieldMapping("yield_low", ["yield_low", "LOW_YLD"]),
        FieldMapping("dirty_price", ["dirty_price", "DIRTY_PRC"]),
        FieldMapping("accrued_interest", ["accrued_interest", "ACCR_INT"]),
        FieldMapping("mod_duration", ["mod_duration", "MOD_DURTN"]),
        FieldMapping("mac_duration", ["mac_duration", "MAC_DURTN"]),
        FieldMapping("convexity", ["convexity", "CONVEXITY"]),
        FieldMapping("dv01", ["dv01", "BPV"]),
        FieldMapping("z_spread", ["z_spread", "ZSPREAD"]),
        FieldMapping("oas", ["oas", "OAS_BID"]),
    ]

    FIXING = [
        FieldMapping("value", ["value", "FIXING_1", "PRIMACT_1", "mid", "MID_PRICE"]),
        FieldMapping("volume", ["volume", "ACVOL_UNS"]),
    ]

    @classmethod
    def get_mappings(cls, data_shape: str) -> list[FieldMapping]:
        """Get field mappings for a data shape."""
        return getattr(cls, data_shape.upper(), cls.OHLCV)

    @classmethod
    def extract_row(cls, row: pd.Series, data_shape: str) -> dict[str, Any]:
        """Extract all mapped fields from a row."""
        shape = DataShape(data_shape.lower())
        frame = cls.normalize_frame(row.to_frame().T, shape)
        required = SHAPES[shape].required
        if required and (required not in frame or pd.isna(frame[required].iat[0])):
            raise ValueError(f"Required field '{required}' not found in row")
        return {
            field.target: frame[field.target].iat[0]
            if field.target in frame and pd.notna(frame[field.target].iat[0])
            else None
            for field in cls.get_mappings(shape)
        }

    @staticmethod
    def single_instrument(data: pd.DataFrame, ric: str | None = None) -> pd.DataFrame:
        """Flatten a single (RIC, field) response without merging instruments."""
        if not isinstance(data.columns, pd.MultiIndex):
            return data
        instruments = data.columns.get_level_values(0).unique()
        if (
            data.columns.nlevels != 2
            or len(instruments) != 1
            or (ric is not None and instruments[0] != ric)
        ):
            raise DataRetrievalError(
                f"Unexpected history columns for {ric}: {instruments.tolist()}"
            )
        return data.droplevel(0, axis=1)

    @classmethod
    def provider_frame(
        cls, data: pd.DataFrame, data_shape: DataShape, ric: str
    ) -> pd.DataFrame:
        """Only a genuinely empty response can provide zero-row coverage."""
        if data.empty:
            return data
        try:
            frame = cls.writable_frame(cls.single_instrument(data, ric), data_shape)
        except (TypeError, ValueError) as exc:
            raise DataRetrievalError(f"Invalid history for {ric}: {exc}") from exc
        if frame.empty:
            raise DataRetrievalError(
                f"No writable {data_shape.value} observations for {ric}"
            )
        return frame

    @classmethod
    def normalize_frame(
        cls,
        data: pd.DataFrame,
        data_shape: DataShape | dict[str, str],
        *,
        keep_extra: bool = False,
    ) -> pd.DataFrame:
        """Resolve aliases case-insensitively, with canonical columns first.

        Generic fetch callers may supply ordered aliases instead of a shape.
        Storage always provides a shape and retains only its writable columns.
        """
        data = cls.single_instrument(data)
        mappings: dict[str, list[str]] = {}
        if isinstance(data_shape, dict):
            spec = None
            remapped = {source.upper() for source in data_shape}
            for source, target in data_shape.items():
                if target not in mappings:
                    mappings[target] = [] if target.upper() in remapped else [target]
                mappings[target].append(source)
        else:
            spec = SHAPES[data_shape]
            mappings = {field: [field] for field in spec.fields}
            mappings.update({m.target: m.sources for m in cls.get_mappings(data_shape)})

        positions: dict[str, list[int]] = {}
        for i, name in enumerate(data.columns):
            positions.setdefault(str(name).upper(), []).append(i)
        # A normalized "bid" must precede raw "BID" regardless of column order.
        for indices in positions.values():
            if len(indices) > 1:
                indices.sort(key=lambda i: data.columns[i] not in mappings)
        fields: dict[str, pd.Series] = {}

        def fallback(target: str, values: pd.Series) -> None:
            if target not in fields:
                fields[target] = values
                return
            current = fields[target]
            if current.isna().any():
                # Nullable integers cannot accept fractional midpoints.
                if pd.api.types.is_integer_dtype(
                    current
                ) and not pd.api.types.is_integer_dtype(values):
                    current = current.astype("Float64")
                fields[target] = current.where(current.notna(), values)

        matched: set[str] = set()
        for target, sources in mappings.items():
            for key in dict.fromkeys(source.upper() for source in sources):
                matched.add(key)
                for i in positions.get(key, []):
                    fallback(target, data.iloc[:, i])

        if keep_extra or spec is None:
            for i, name in enumerate(data.columns):
                if str(name).upper() not in matched:
                    fallback(name, data.iloc[:, i])

        derived_spec = spec
        if derived_spec is None and {"yield", "open_price"}.issubset(mappings):
            derived_spec = SHAPES[DataShape.BOND]
        if derived_spec is None:
            return pd.DataFrame(fields, index=data.index)

        for target, bid, ask in derived_spec.midpoints:
            if target in fields:
                fields[target] = pd.to_numeric(fields[target], errors="coerce")
                if not fields[target].isna().any():
                    continue
            if bid in fields and ask in fields:
                fallback(
                    target,
                    (
                        pd.to_numeric(fields[bid], errors="coerce")
                        + pd.to_numeric(fields[ask], errors="coerce")
                    )
                    / 2,
                )
            if target == "yield":
                for i in positions.get("SEC_YLD_1", []):
                    fallback(target, pd.to_numeric(data.iloc[:, i], errors="coerce"))
            if target != "mid" and bid in fields:
                fallback(target, pd.to_numeric(fields[bid], errors="coerce"))

        if (
            derived_spec is SHAPES[DataShape.BOND]
            and "price" in fields
            and "accrued_interest" in fields
        ):
            fallback(
                "dirty_price",
                pd.to_numeric(fields["price"], errors="coerce")
                + pd.to_numeric(fields["accrued_interest"], errors="coerce"),
            )

        if keep_extra or spec is None:
            return pd.DataFrame(fields, index=data.index)
        return pd.DataFrame(
            {k: fields[k] for k in spec.fields if k in fields}, index=data.index
        )

    @classmethod
    def writable_frame(cls, data: pd.DataFrame, data_shape: DataShape) -> pd.DataFrame:
        """Apply storage constraints and deduplicate at PostgreSQL key precision."""
        spec = SHAPES[data_shape]
        frame = cls.normalize_frame(data, data_shape)
        required = spec.required
        if required:
            if required not in frame:
                if data_shape == DataShape.OHLCV:
                    return frame.iloc[:0]
                raise ValueError(f"Required field '{required}' not found")
            if data_shape == DataShape.OHLCV:
                frame = frame.dropna(subset=[required])
            elif frame[required].isna().any():
                raise ValueError(f"Required field '{required}' not found in row")
        index = pd.DatetimeIndex(
            pd.to_datetime(frame.index, utc=True, format="mixed")
        ).floor("us")
        if index.hasnans:
            raise ValueError("Missing observation timestamp")
        frame.index = index.normalize() if spec.time_key == "date" else index
        if not frame.index.is_unique:
            frame = frame.loc[~frame.index.duplicated(keep="last")]
        return frame

    @classmethod
    def calculate_mid(cls, bid: Any, ask: Any) -> float | None:
        """Calculate mid from bid/ask if both available."""
        if pd.notna(bid) and pd.notna(ask):
            return (float(bid) + float(ask)) / 2
        return None
