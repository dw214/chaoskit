"""PodChaos experiment implementation."""

from typing import Any, ClassVar, Dict, List, Optional

from pydantic import Field, model_validator

from chaos_sdk.experiments._params import CRDInteger
from chaos_sdk.models.base import BaseChaos
from chaos_sdk.models.enums import PodChaosAction
from chaos_sdk.models.names import DNSLabel
from chaos_sdk.models.selector import ChaosSelector


class PodChaos(BaseChaos):
    """Pod-level chaos experiment (pod-failure, pod-kill, container-kill)."""

    kind: ClassVar[str] = "PodChaos"

    action: PodChaosAction
    container_names: Optional[List[DNSLabel]] = None
    grace_period: Optional[CRDInteger] = Field(default=None, ge=0, le=2**63 - 1)
    scheduler: Optional[Dict[str, Any]] = None

    @model_validator(mode="after")
    def validate_action_params(self) -> "PodChaos":
        if self.scheduler is not None:
            raise ValueError("PodChaos has no scheduler field. Use a separate Schedule resource.")

        if self.action == PodChaosAction.CONTAINER_KILL:
            if not self.container_names:
                raise ValueError(
                    "container-kill requires container_names, e.g.: "
                    "container_names=['nginx', 'sidecar']"
                )
        elif self.container_names is not None:
            raise ValueError("container_names is only valid when action='container-kill'")

        if self.action != PodChaosAction.POD_KILL and self.grace_period is not None:
            raise ValueError("grace_period is only valid when action='pod-kill'")

        return self

    def _build_action_spec(self) -> Dict[str, Any]:
        spec: Dict[str, Any] = {"action": self.action.value}

        if self.action == PodChaosAction.CONTAINER_KILL and self.container_names:
            spec["containerNames"] = self.container_names

        if self.action == PodChaosAction.POD_KILL and self.grace_period is not None:
            spec["gracePeriod"] = self.grace_period

        return spec

    @classmethod
    def pod_failure(
        cls, selector: ChaosSelector, duration: Optional[str] = "30s", **kwargs: Any
    ) -> "PodChaos":
        """Create pod-failure chaos."""
        return cls(
            action=PodChaosAction.POD_FAILURE, selector=selector, duration=duration, **kwargs
        )

    @classmethod
    def pod_kill(
        cls, selector: ChaosSelector, grace_period: Optional[int] = None, **kwargs: Any
    ) -> "PodChaos":
        """Create pod-kill chaos."""
        return cls(
            action=PodChaosAction.POD_KILL, selector=selector, grace_period=grace_period, **kwargs
        )

    @classmethod
    def container_kill(
        cls,
        selector: ChaosSelector,
        container_names: List[str],
        grace_period: Optional[int] = None,
        **kwargs: Any,
    ) -> "PodChaos":
        """Create container-kill chaos."""
        return cls(
            action=PodChaosAction.CONTAINER_KILL,
            selector=selector,
            container_names=container_names,
            grace_period=grace_period,
            **kwargs,
        )
