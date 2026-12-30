"""Shared wire format for experiments on specific containers of selected Pods."""

from typing import Any, Dict, List, Optional

from pydantic import Field, field_validator

from chaos_sdk.models.base import BaseChaos
from chaos_sdk.models.names import DNSLabel


class ContainerChaos(BaseChaos):
    """Defer container selection to the controller and default to a 30 second lifetime."""

    duration: Optional[str] = "30s"
    container_names: Optional[List[DNSLabel]] = Field(
        default=None, min_length=1, serialization_alias="containerNames"
    )

    @field_validator("container_names")
    @classmethod
    def distinct_containers(cls, names: Optional[List[str]]) -> Optional[List[str]]:
        if names and len(names) != len(set(names)):
            raise ValueError("container_names must not contain duplicates")
        return names

    def _build_action_spec(self) -> Dict[str, Any]:
        # BaseChaos renders metadata and the common selector, mode and lifetime.
        # Exclude by Python field name before applying aliases (e.g. JVM spec.name).
        return self.model_dump(
            mode="json", by_alias=True, exclude_none=True, exclude=set(BaseChaos.model_fields)
        )
