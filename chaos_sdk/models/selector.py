"""Pod target selection shared by source and destination selectors."""

from typing import Any, Callable, Dict, List, Literal, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel
from typing_extensions import Annotated

from chaos_sdk.exceptions import AmbiguousSelectorError
from chaos_sdk.models.names import LabelKey, LabelValue, NamespaceName, ResourceName

PodPhase = Literal["Pending", "Running", "Succeeded", "Failed", "Unknown"]
PodNames = Annotated[List[ResourceName], Field(min_length=1)]
FieldKey = Annotated[str, Field(pattern=r"^\S+$")]


class _LabelExpression(BaseModel):
    """A Kubernetes LabelSelectorRequirement."""

    model_config = ConfigDict(extra="forbid")

    key: LabelKey
    operator: Literal["In", "NotIn", "Exists", "DoesNotExist"]
    values: List[LabelValue] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_values(self) -> "_LabelExpression":
        if self.operator in ("In", "NotIn") and not self.values:
            raise ValueError(f"{self.operator} requires a non-empty list of values")
        if self.operator in ("Exists", "DoesNotExist") and self.values:
            raise ValueError(f"{self.operator} requires an empty or absent list of values")
        return self


class ChaosSelector(BaseModel):
    """Select explicit pods or combine namespace, label, node and other filters."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
        revalidate_instances="always",
    )

    namespaces: List[NamespaceName] = Field(default_factory=list)
    label_selectors: Dict[LabelKey, LabelValue] = Field(default_factory=dict)
    pods: Dict[NamespaceName, PodNames] = Field(default_factory=dict)
    field_selectors: Dict[FieldKey, str] = Field(default_factory=dict)
    annotation_selectors: Dict[LabelKey, str] = Field(default_factory=dict)
    nodes: List[ResourceName] = Field(default_factory=list)
    node_selectors: Dict[LabelKey, LabelValue] = Field(default_factory=dict)
    pod_phase_selectors: List[PodPhase] = Field(default_factory=list)
    expression_selectors: List[Dict[str, Any]] = Field(default_factory=list)

    @field_validator("expression_selectors")
    @classmethod
    def validate_expressions(cls, expressions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        # Preserve the SDK's dictionary-based interface for existing callers.
        return [
            _LabelExpression.model_validate(item).model_dump(exclude_unset=True)
            for item in expressions
        ]

    @model_validator(mode="wrap")
    @classmethod
    def validate_scope(
        cls, value: Any, handler: Callable[[Any], "ChaosSelector"]
    ) -> "ChaosSelector":
        if isinstance(value, cls):
            # Revalidation can reuse the original fields_set across experiments.
            # A fresh mapping keeps their mutable filters and field tracking independent.
            value = value._active_filters()
        selector = handler(value)
        selector._check_scope()
        return selector

    def _active_filters(self) -> Dict[str, Any]:
        active = {key: value for key, value in self if value}
        if not active:
            raise AmbiguousSelectorError("At least one selection method must be specified")

        # An emptied label or pod filter could turn a targeted experiment into a namespace-wide one.
        empty = self.model_fields_set - active.keys()
        if empty:
            raise AmbiguousSelectorError(f"Empty selector filters: {', '.join(sorted(empty))}")

        # A caller can populate a default dict/list in place. Once observed, it
        # must never silently disappear during a later render or exclude_unset.
        self.model_fields_set.update(active)
        return active

    def _check_scope(self) -> None:
        active = self._active_filters().keys()
        # The upstream selector appends results once per namespace and named pod.
        if len(self.namespaces) != len(set(self.namespaces)):
            raise AmbiguousSelectorError("Duplicate namespaces could select a pod more than once")

        # Chaos Mesh returns explicitly named pods without evaluating the other selectors.
        if self.pods:
            ignored = active - {"pods", "namespaces"}
            if ignored:
                raise AmbiguousSelectorError(
                    f"Chaos Mesh ignores {', '.join(sorted(ignored))} when 'pods' is set"
                )
            if self.namespaces and set(self.namespaces) != set(self.pods):
                raise AmbiguousSelectorError("Explicit pod namespaces must match 'namespaces'")
            if any(len(names) != len(set(names)) for names in self.pods.values()):
                raise AmbiguousSelectorError("Duplicate pod names in the same namespace")

    @classmethod
    def from_labels(
        cls, labels: Dict[str, str], namespaces: Optional[List[str]] = None
    ) -> "ChaosSelector":
        """Target pods by label, defaulting to the experiment's namespace."""
        if namespaces is None or namespaces == []:
            return cls(label_selectors=labels)
        return cls(namespaces=namespaces, label_selectors=labels)

    @classmethod
    def from_pods(cls, namespace: str, pod_names: List[str]) -> "ChaosSelector":
        """Target specific pods by namespace and name."""
        return cls(namespaces=[namespace], pods={namespace: pod_names})

    @model_serializer(mode="wrap")
    def _serialize_filters(self, handler: SerializerFunctionWrapHandler) -> Dict[str, Any]:
        # Empty defaults must stay implicit when a dumped model is parsed again.
        self._active_filters()
        return {key: value for key, value in handler(self).items() if value}

    def to_crd_dict(self) -> Dict[str, Any]:
        """Return a detached, validated selector using Chaos Mesh field names."""
        return type(self).model_validate(self).model_dump(by_alias=True)

    def __str__(self) -> str:
        if self.pods:
            pods = ", ".join(f"{ns}/{','.join(names)}" for ns, names in self.pods.items())
            return f"Pods: {pods}"
        if self.label_selectors:
            labels = ", ".join(f"{k}={v}" for k, v in self.label_selectors.items())
            scope = f" in {', '.join(self.namespaces)}" if self.namespaces else ""
            return f"Labels: {labels}{scope}"
        return "Custom selector"
