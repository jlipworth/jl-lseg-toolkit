"""
Scheduler data models.

Pydantic models for job definitions, instrument specifications, and results.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Self

from apscheduler.triggers.cron import CronTrigger
from pydantic import BaseModel, Field, PrivateAttr, model_validator

from lseg_toolkit.timeseries.enums import Granularity
from lseg_toolkit.timeseries.fed_funds import parse_ff_continuous_rank
from lseg_toolkit.timeseries.scheduler.universes import (
    InstrumentSpec as InstrumentSpec,
)
from lseg_toolkit.timeseries.scheduler.universes import (
    build_universe,
    get_available_groups,
)
from lseg_toolkit.timeseries.storage.types import SHAPES

# Keep the original enum import available without a second group list.
InstrumentGroup = StrEnum(  # type: ignore[misc]  # mypy requires literal enum members
    "InstrumentGroup", {name.upper(): name for name in get_available_groups()}
)


class JobSchedule(BaseModel):
    """Schedule definition for an extraction job."""

    cron: str = Field(..., description="Cron expression (e.g., '0 18 * * mon-fri')")
    timezone: str = Field(default="America/New_York", description="Timezone for cron")


class JobDefinition(BaseModel):
    """Definition of an extraction job."""

    name: str = Field(..., min_length=1, description="Unique job name")
    description: str | None = Field(default=None, description="Job description")
    instrument_group: str = Field(..., description="Instrument group to extract")
    granularity: Granularity = Field(
        default=Granularity.DAILY, description="Data granularity"
    )
    schedule: JobSchedule = Field(..., description="Cron schedule")
    priority: int = Field(
        default=50, ge=1, le=100, description="Job priority (1=highest)"
    )
    enabled: bool = Field(default=True, description="Whether job is active")
    lookback_days: int = Field(
        default=5, ge=1, description="Days to look back for gaps"
    )
    max_chunk_days: int = Field(
        default=30, ge=1, description="Max days per extraction chunk"
    )

    _instruments: list[InstrumentSpec] = PrivateAttr()

    @classmethod
    def from_row(cls, row: dict) -> Self:
        """Validate the flat scheduler_jobs representation."""
        return cls.model_validate({**row, "schedule": {"cron": row["schedule_cron"]}})

    @model_validator(mode="after")
    def validate_job(self) -> Self:
        CronTrigger.from_crontab(self.schedule.cron, timezone=self.schedule.timezone)
        if self.granularity == Granularity.TICK:
            raise ValueError("Tick extraction is not supported by the scheduler")
        self._instruments = build_universe(self.instrument_group)
        for spec in self._instruments:
            SHAPES[spec.data_shape].validate(self.granularity)
            ff_rank = parse_ff_continuous_rank(spec.symbol)
            if ff_rank is not None and self.granularity not in (
                Granularity.DAILY,
                Granularity.HOURLY,
            ):
                raise ValueError("Fed Funds jobs support only daily/hourly granularity")
        return self

    @property
    def instruments(self) -> list[InstrumentSpec]:
        return self._instruments


@dataclass
class ExtractionResult:
    """Result of extracting data for a single instrument."""

    instrument_id: int
    symbol: str
    success: bool
    rows_extracted: int = 0
    start_date: date | None = None
    end_date: date | None = None
    error: str | None = None
    skipped: bool = False


@dataclass
class JobRunResult:
    """Result of a complete job run."""

    job_id: int
    run_id: int
    status: str
    instruments_total: int
    instruments_success: int
    instruments_failed: int
    rows_extracted: int
    errors: list[str]
    instruments_skipped: int = 0
