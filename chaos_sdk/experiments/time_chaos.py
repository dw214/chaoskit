"""Clock offsets for selected containers."""

from enum import Enum
from typing import Any, ClassVar, List, Optional, Sequence

from pydantic import Field, field_validator

from chaos_sdk.experiments._container import ContainerChaos
from chaos_sdk.models.selector import ChaosSelector
from chaos_sdk.utils import parse_duration


class ClockID(str, Enum):
    """Clock names supported by the Chaos Mesh time injector."""

    REALTIME = "CLOCK_REALTIME"
    MONOTONIC = "CLOCK_MONOTONIC"
    PROCESS_CPUTIME_ID = "CLOCK_PROCESS_CPUTIME_ID"
    THREAD_CPUTIME_ID = "CLOCK_THREAD_CPUTIME_ID"
    MONOTONIC_RAW = "CLOCK_MONOTONIC_RAW"
    REALTIME_COARSE = "CLOCK_REALTIME_COARSE"
    MONOTONIC_COARSE = "CLOCK_MONOTONIC_COARSE"
    BOOTTIME = "CLOCK_BOOTTIME"
    REALTIME_ALARM = "CLOCK_REALTIME_ALARM"
    BOOTTIME_ALARM = "CLOCK_BOOTTIME_ALARM"


class TimeChaos(ContainerChaos):
    """Shift one or more clocks by a signed Go duration."""

    kind: ClassVar[str] = "TimeChaos"

    time_offset: str = Field(serialization_alias="timeOffset")
    clock_ids: List[ClockID] = Field(
        default_factory=lambda: [ClockID.REALTIME], min_length=1, serialization_alias="clockIds"
    )

    @field_validator("time_offset")
    @classmethod
    def validate_offset(cls, value: str) -> str:
        magnitude = value[1:] if value.startswith(("+", "-")) else value
        if parse_duration(magnitude) <= 0:
            raise ValueError("Clock offset must be nonzero")
        return value

    @field_validator("clock_ids")
    @classmethod
    def distinct_clocks(cls, clocks: List[ClockID]) -> List[ClockID]:
        if len(clocks) != len(set(clocks)):
            raise ValueError("clock_ids must not contain duplicates")
        return clocks

    @classmethod
    def create_offset(
        cls,
        selector: ChaosSelector,
        time_offset: str,
        clock_ids: Optional[Sequence[str]] = None,
        **kwargs: Any,
    ) -> "TimeChaos":
        """Shift CLOCK_REALTIME by default, preserving the exact signed offset."""
        if clock_ids is not None:
            kwargs["clock_ids"] = clock_ids
        return cls(selector=selector, time_offset=time_offset, **kwargs)
