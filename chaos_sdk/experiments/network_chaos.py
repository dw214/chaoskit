"""NetworkChaos experiment implementation."""

import re
from typing import Any, ClassVar, Dict, List, Optional, Tuple, Union

from pydantic import AfterValidator, Field, field_validator, model_validator
from typing_extensions import Annotated

from chaos_sdk.experiments._params import CRDInteger, ExperimentParams
from chaos_sdk.models.base import BaseChaos, validate_mode_value
from chaos_sdk.models.enums import ChaosMode, NetworkChaosAction, NetworkDirection
from chaos_sdk.models.selector import ChaosSelector
from chaos_sdk.utils import validate_network_param_format, validate_percentage

_NETEM_FIELDS = {"delay", "loss", "duplicate", "corrupt", "rate"}
_TC_FIELDS = _NETEM_FIELDS | {"bandwidth"}
_Percentage = Annotated[str, AfterValidator(validate_percentage)]


class NetworkReorderParams(ExperimentParams):
    """Packet reordering is part of a delay rule."""

    reorder: _Percentage
    correlation: _Percentage = "0"
    gap: CRDInteger = Field(ge=0, le=2**63 - 1)


class NetworkDelayParams(ExperimentParams):
    """Network latency, jitter, and optional packet reordering."""

    latency: str
    jitter: str = "0ms"
    correlation: _Percentage = "0"
    reorder: Optional[NetworkReorderParams] = None

    @field_validator("latency", "jitter")
    @classmethod
    def validate_duration_format(cls, value: str) -> str:
        return validate_network_param_format(value, "latency/jitter")


class NetworkLossParams(ExperimentParams):
    """Parameters for network packet loss chaos."""

    loss: _Percentage
    correlation: _Percentage = "0"


class NetworkDuplicateParams(ExperimentParams):
    """Parameters for network packet duplication chaos."""

    duplicate: _Percentage
    correlation: _Percentage = "0"


class NetworkCorruptParams(ExperimentParams):
    """Parameters for network packet corruption chaos."""

    corrupt: _Percentage
    correlation: _Percentage = "0"


class NetworkPartitionParams(ExperimentParams):
    """A partition may use only external targets, supplied on NetworkChaos."""

    direction: NetworkDirection
    target: Optional[ChaosSelector] = None


class NetworkRateParams(ExperimentParams):
    """Rate limit that can be combined with other netem rules."""

    rate: str

    @field_validator("rate")
    @classmethod
    def validate_rate(cls, value: str) -> str:
        match = re.fullmatch(r"([0-9]+)\s*([kmgt]?(?:bit|bps))", value.strip().lower())
        if not match or not 0 < int(match[1]) < 2**64:
            raise ValueError("rate needs a positive integer and a unit such as 'mbit' or 'mbps'")
        return "".join(match.groups())


class NetworkBandwidthParams(NetworkRateParams):
    """Token bucket settings, serialized as CRD integers."""

    limit: CRDInteger = Field(ge=1, le=2**31 - 1)
    buffer: CRDInteger = Field(ge=1, le=2**31 - 1)
    peakrate: Optional[CRDInteger] = Field(default=None, ge=0, le=2**63 - 1)
    minburst: Optional[CRDInteger] = Field(default=None, ge=0, le=2**31 - 1)


class NetworkChaos(BaseChaos):
    """Network fault with independent source and optional peer pod selection."""

    kind: ClassVar[str] = "NetworkChaos"

    action: NetworkChaosAction
    delay: Optional[NetworkDelayParams] = None
    loss: Optional[NetworkLossParams] = None
    duplicate: Optional[NetworkDuplicateParams] = None
    corrupt: Optional[NetworkCorruptParams] = None
    rate: Optional[NetworkRateParams] = None
    bandwidth: Optional[NetworkBandwidthParams] = None
    partition: Optional[NetworkPartitionParams] = None
    reorder: Optional[NetworkReorderParams] = None

    direction: Optional[NetworkDirection] = None
    device: Optional[str] = Field(default=None, min_length=1)
    external_targets: Optional[List[str]] = Field(default=None, min_length=1)
    target: Optional[ChaosSelector] = None
    target_mode: Optional[ChaosMode] = None
    target_value: Optional[str] = None
    target_device: Optional[str] = Field(default=None, min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _inline_tc_parameter(cls, data: Any) -> Any:
        """Accept legacy tc_parameter dictionaries as typed, inline CRD fields."""
        if not isinstance(data, dict) or "tc_parameter" not in data:
            return data

        data = data.copy()
        params = data.pop("tc_parameter")
        if params is None:
            return data
        if not isinstance(params, dict) or params.keys() - _TC_FIELDS:
            raise ValueError("tc_parameter must contain only traffic control fields")
        if params.keys() & data.keys():
            raise ValueError("Duplicate traffic control fields supplied in tc_parameter")
        data.update(params)
        return data

    @field_validator("external_targets")
    @classmethod
    def validate_external_targets(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if any(not target or re.search(r"\s", target) for target in value or []):
            raise ValueError("external_targets cannot contain empty targets or whitespace")
        return value

    @property
    def _peers(self) -> Tuple[Optional[NetworkDirection], Optional[ChaosSelector]]:
        if self.partition:
            return self.partition.direction, self.partition.target
        return self.direction, self.target

    @model_validator(mode="after")
    def validate_targets(self) -> "NetworkChaos":
        if self.partition and (
            self.action != NetworkChaosAction.PARTITION or self.target or self.direction
        ):
            raise ValueError("Specify partition parameters only once, for action='partition'")

        direction, target = self._peers
        if target:
            validate_mode_value(self.target_mode or ChaosMode.ALL, self.target_value)
        elif self.target_mode or self.target_value is not None or self.target_device:
            raise ValueError("target_mode, target_value and target_device require a pod target")

        if self.action == NetworkChaosAction.PARTITION:
            if not target and not self.external_targets:
                raise ValueError("partition requires a pod target or external_targets")
        elif direction in (NetworkDirection.FROM, NetworkDirection.BOTH) and (
            not target or self.external_targets
        ):
            raise ValueError("Non-partition 'from' and 'both' require only a pod target")
        return self

    @model_validator(mode="after")
    def validate_action_params(self) -> "NetworkChaos":
        supplied = {key for key in _TC_FIELDS if getattr(self, key) is not None}
        if self.action == NetworkChaosAction.NETEM:
            if not supplied or not supplied <= _NETEM_FIELDS:
                raise ValueError("netem requires delay, loss, duplicate, corrupt, or rate")
        elif self.action == NetworkChaosAction.PARTITION:
            if supplied:
                raise ValueError("partition does not accept traffic control parameters")
        elif self.action == NetworkChaosAction.REORDER:
            if supplied != {"delay"} or self.reorder is None:
                raise ValueError("Packet reordering requires both delay and reorder parameters")
        elif supplied != {self.action.value}:
            raise ValueError(
                f"Expected only '{self.action.value}' parameters. Use action='netem' to combine rules."
            )

        if self.reorder and (not self.delay or self.delay.reorder):
            raise ValueError("Specify reorder only once and provide a delay with latency")
        return self

    def _build_action_spec(self) -> Dict[str, Any]:
        spec = self.model_dump(include=_TC_FIELDS | {"device"}, exclude_none=True)
        # Older SDKs exposed a standalone reorder action. The CRD only supports delay.reorder.
        action = (
            NetworkChaosAction.DELAY if self.action == NetworkChaosAction.REORDER else self.action
        )
        spec["action"] = action.value
        if self.reorder:
            spec["delay"]["reorder"] = self.reorder.model_dump()

        direction, target = self._peers
        if direction:
            spec["direction"] = direction.value
        if target:
            spec["target"] = {
                "mode": (self.target_mode or ChaosMode.ALL).value,
                "selector": target.to_crd_dict(),
            }
            if self.target_value is not None:
                spec["target"]["value"] = self.target_value
        if self.target_device:
            spec["targetDevice"] = self.target_device
        if self.external_targets:
            spec["externalTargets"] = self.external_targets
        return spec

    @classmethod
    def create_delay(
        cls,
        selector: ChaosSelector,
        latency: str = "100ms",
        jitter: str = "10ms",
        correlation: str = "0",
        **kwargs: Any,
    ) -> "NetworkChaos":
        """Create network delay chaos."""
        return cls(
            action=NetworkChaosAction.DELAY,
            selector=selector,
            delay=NetworkDelayParams(latency=latency, jitter=jitter, correlation=correlation),
            **kwargs,
        )

    @classmethod
    def create_loss(
        cls,
        selector: ChaosSelector,
        loss: str = "20",
        correlation: str = "0",
        **kwargs: Any,
    ) -> "NetworkChaos":
        """Create network packet loss chaos."""
        return cls(
            action=NetworkChaosAction.LOSS,
            selector=selector,
            loss=NetworkLossParams(loss=loss, correlation=correlation),
            **kwargs,
        )

    @classmethod
    def create_netem(cls, selector: ChaosSelector, **kwargs: Any) -> "NetworkChaos":
        """Combine delay, loss, duplicate, corrupt, and rate in a single traffic control rule."""
        return cls(action=NetworkChaosAction.NETEM, selector=selector, **kwargs)

    @classmethod
    def create_partition(
        cls,
        selector: ChaosSelector,
        target: Optional[ChaosSelector] = None,
        direction: NetworkDirection = NetworkDirection.TO,
        *,
        external_targets: Optional[List[str]] = None,
        target_mode: Optional[ChaosMode] = None,
        target_value: Optional[str] = None,
        **kwargs: Any,
    ) -> "NetworkChaos":
        """Partition peer pods or external_targets. All matching peers are selected by default."""
        return cls(
            action=NetworkChaosAction.PARTITION,
            selector=selector,
            partition=NetworkPartitionParams(direction=direction, target=target),
            external_targets=external_targets,
            target_mode=target_mode,
            target_value=target_value,
            **kwargs,
        )

    @classmethod
    def create_bandwidth(
        cls,
        selector: ChaosSelector,
        rate: str = "1mbps",
        limit: Union[int, str] = "1000",
        buffer: Union[int, str] = "10000",
        peakrate: Optional[Union[int, str]] = None,
        minburst: Optional[Union[int, str]] = None,
        **kwargs: Any,
    ) -> "NetworkChaos":
        """Create network bandwidth limitation chaos."""
        return cls(
            action=NetworkChaosAction.BANDWIDTH,
            selector=selector,
            bandwidth=NetworkBandwidthParams.model_validate(
                {
                    "rate": rate,
                    "limit": limit,
                    "buffer": buffer,
                    "peakrate": peakrate,
                    "minburst": minburst,
                }
            ),
            **kwargs,
        )
