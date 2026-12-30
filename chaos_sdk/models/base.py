"""Shared validation and CRD rendering for all Chaos Mesh experiments."""

import re
from abc import ABC, abstractmethod
from typing import Any, ClassVar, Dict, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from chaos_sdk.config import ChaosSettings, config
from chaos_sdk.models.enums import ChaosMode
from chaos_sdk.models.names import NamespaceName, ResourceName
from chaos_sdk.models.selector import ChaosSelector
from chaos_sdk.utils import generate_unique_name, parse_duration


def validate_mode_value(mode: ChaosMode, value: Optional[str]) -> None:
    """Validate a source or target selector using the Chaos Mesh webhook's integer rules."""
    if mode in (ChaosMode.ONE, ChaosMode.ALL):
        if value:
            raise ValueError(
                f"Mode '{mode.value}' ignores 'value'. Omit it or select a fixed mode."
            )
        return

    # Go's strconv.Atoi rejects decimal points, whitespace, Unicode digits and underscores.
    if not value or not re.fullmatch(r"\+?[0-9]+", value) or not 0 < int(value) < 2**63:
        raise ValueError(f"Mode '{mode.value}' requires a positive integer string for 'value'")
    if mode != ChaosMode.FIXED and int(value) > 100:
        raise ValueError(f"Mode '{mode.value}' requires a percentage between 1 and 100")


class BaseChaos(BaseModel, ABC):
    """Experiment template. Subclasses contribute only their action-specific spec."""

    model_config = ConfigDict(
        extra="forbid", revalidate_instances="always", validate_assignment=True
    )

    kind: ClassVar[str] = ""
    name: ResourceName = Field(default=None, validate_default=True)
    namespace: NamespaceName = "default"
    selector: ChaosSelector
    mode: ChaosMode = ChaosMode.ONE
    value: Optional[str] = None
    duration: Optional[str] = None
    remote_cluster: Optional[ResourceName] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Direct SDK extensions historically used their class name as the CRD kind.
        if not cls.kind:
            cls.kind = cls.__name__

    @field_validator("name", mode="before")
    @classmethod
    def generate_name_if_missing(cls, value: Optional[str]) -> str:
        return generate_unique_name(cls.kind.lower()) if value is None else value

    @field_validator("duration")
    @classmethod
    def validate_duration_format(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and parse_duration(value) <= 0:
            raise ValueError("Experiment duration must be positive")
        return value

    @model_validator(mode="after")
    def validate_selection(self) -> "BaseChaos":
        validate_mode_value(self.mode, self.value)
        return self

    @abstractmethod
    def _build_action_spec(self) -> Dict[str, Any]:
        """Build action-specific spec fields."""

    @staticmethod
    def admission_requirements(spec: Dict[str, Any]) -> Dict[str, Any]:
        """Fields that must survive server defaulting before a live create is safe."""
        return {}

    @staticmethod
    def injection_error(spec: Dict[str, Any], status: Dict[str, Any]) -> Optional[str]:
        """Detect a failed action even if the common status says AllInjected."""
        return None

    def to_crd(self, *, settings: Optional[ChaosSettings] = None) -> Dict[str, Any]:
        """Render a validated snapshot, including edits made inside mutable fields."""
        current = type(self).model_validate(self)
        settings = settings or config.snapshot()
        spec: Dict[str, Any] = {
            "selector": current.selector.to_crd_dict(),
            "mode": current.mode.value,
        }
        if current.value is not None:
            spec["value"] = current.value
        if current.duration is not None:
            spec["duration"] = current.duration
        if current.remote_cluster is not None:
            spec["remoteCluster"] = current.remote_cluster
        action = current._build_action_spec()
        conflicts = action.keys() & {"selector", "mode", "value", "duration", "remoteCluster"}
        if conflicts:
            raise ValueError(
                f"Action cannot override common fields: {', '.join(sorted(conflicts))}"
            )
        spec.update(action)

        return {
            "apiVersion": f"{settings.api_group}/{settings.api_version}",
            "kind": current.kind,
            "metadata": {"name": current.name, "namespace": current.namespace},
            "spec": spec,
        }

    def __str__(self) -> str:
        return f"{self.kind}(name={self.name}, selector={self.selector}, mode={self.mode.value})"
