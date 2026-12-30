"""Delay I/O on the device backing a dedicated test volume."""

import re
from enum import Enum
from typing import Any, ClassVar

from pydantic import field_validator, model_validator

from chaos_sdk.experiments._container import ContainerChaos
from chaos_sdk.experiments._params import ExperimentParams
from chaos_sdk.models.names import dns_label_field
from chaos_sdk.models.selector import ChaosSelector
from chaos_sdk.utils import parse_duration


class BlockChaosAction(str, Enum):
    DELAY = "delay"


class BlockDelayParams(ExperimentParams):
    """Block delay distribution. Correlation is a fraction in [0, 1]."""

    latency: str
    # The 2.8 controller parses both strings even when admission skips defaulting.
    jitter: str = "0ms"
    correlation: str = "0"

    @field_validator("correlation")
    @classmethod
    def validate_correlation(cls, value: str) -> str:
        # chaos-driver v0.2.1 scales a unit fraction to an integer.
        if not re.fullmatch(r"(?:0(?:\.[0-9]+)?|1(?:\.0+)?)", value):
            raise ValueError("Block delay correlation must be between 0 and 1")
        return value

    @model_validator(mode="after")
    def validate_distribution(self) -> "BlockDelayParams":
        latency = parse_duration(self.latency)
        jitter = parse_duration(self.jitter)
        if latency <= 0:
            raise ValueError("Block delay latency must be positive")
        # chaos-driver v0.2.1 ioem_random takes signed 32-bit jitter in nanoseconds
        # and samples latency +/- jitter. Avoid narrowing overflow and negative delays.
        if jitter > (2**31 - 1) / 1_000_000_000:
            raise ValueError("Block delay jitter exceeds 2147483647ns")
        if jitter > latency:
            raise ValueError("Block delay jitter cannot exceed latency")
        return self


class BlockChaos(ContainerChaos):
    """Select a Pod volume by name. The underlying device must be isolated."""

    kind: ClassVar[str] = "BlockChaos"
    action: BlockChaosAction
    volume_name: str = dns_label_field(serialization_alias="volumeName")
    delay: BlockDelayParams

    @classmethod
    def create_delay(
        cls,
        selector: ChaosSelector,
        volume_name: str,
        latency: str,
        jitter: str = "0ms",
        correlation: str = "0",
        **kwargs: Any,
    ) -> "BlockChaos":
        """Delay requests to a named volume using the Chaos Mesh block driver."""
        return cls(
            selector=selector,
            action=BlockChaosAction.DELAY,
            volume_name=volume_name,
            delay=BlockDelayParams(latency=latency, jitter=jitter, correlation=correlation),
            **kwargs,
        )
