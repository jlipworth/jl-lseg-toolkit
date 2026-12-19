"""Data models for the timeseries module."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


@dataclass
class RollEvent:
    """Roll event for continuous contract construction.

    Attributes:
        roll_date: Date of the roll
        from_contract: Contract being rolled out of (e.g., 'TYH5')
        to_contract: Contract being rolled into (e.g., 'TYM5')
        from_price: Price of from_contract at roll
        to_price: Price of to_contract at roll
        price_gap: to_price - from_price
        adjustment_factor: Ratio adjustment factor (to_price / from_price)
        roll_method: Method used to determine roll date
    """

    roll_date: date
    from_contract: str
    to_contract: str
    from_price: float
    to_price: float
    price_gap: float = field(init=False)
    adjustment_factor: float = field(init=False)
    roll_method: str = ""

    def __post_init__(self) -> None:
        """Calculate derived fields."""
        self.price_gap = self.to_price - self.from_price
        if self.from_price != 0:
            self.adjustment_factor = self.to_price / self.from_price
        else:
            self.adjustment_factor = 1.0

    def to_dict(self) -> dict[str, str | float]:
        """Convert to dictionary for serialization."""
        return {
            "roll_date": self.roll_date.isoformat(),
            "from_contract": self.from_contract,
            "to_contract": self.to_contract,
            "from_price": self.from_price,
            "to_price": self.to_price,
            "price_gap": self.price_gap,
            "adjustment_factor": self.adjustment_factor,
            "roll_method": self.roll_method,
        }


__all__ = ["RollEvent"]
