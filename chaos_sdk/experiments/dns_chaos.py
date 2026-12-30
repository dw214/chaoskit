"""DNS response faults using Chaos Mesh's DNS server."""

import re
from enum import Enum
from typing import Any, ClassVar, List, Optional

from pydantic import AfterValidator, Field, field_validator
from typing_extensions import Annotated

from chaos_sdk.experiments._container import ContainerChaos
from chaos_sdk.models.selector import ChaosSelector


class DNSChaosAction(str, Enum):
    ERROR = "error"
    RANDOM = "random"


def _domain_pattern(value: str) -> str:
    # The plugin inserts an additional absolute name for non-wildcard patterns.
    # Canonicalize before checking for duplicate entries in its trie.
    if value.endswith(".") and "*" not in value:
        value = value[:-1]
    labels = value.split(".")
    if (
        len(value) > 253
        or "*" in value[:-1]
        or any(not re.fullmatch(r"[A-Za-z0-9_?*-]{1,63}", label) for label in labels)
    ):
        raise ValueError("Expected a DNS name with optional '?' and at most one trailing '*'")
    return value.lower()


DNSPattern = Annotated[str, AfterValidator(_domain_pattern)]


class DNSChaos(ContainerChaos):
    """Affect matching DNS queries from selected Pods.

    Omitting patterns affects all names. An explicitly empty list is rejected
    so a filter that produced no matches cannot broaden an experiment.
    """

    kind: ClassVar[str] = "DNSChaos"
    action: DNSChaosAction
    patterns: Optional[List[DNSPattern]] = Field(default=None, min_length=1)

    @field_validator("patterns")
    @classmethod
    def distinct_patterns(cls, patterns: Optional[List[str]]) -> Optional[List[str]]:
        if patterns and len(patterns) != len(set(patterns)):
            raise ValueError("patterns must not contain duplicate domains")
        return patterns

    @classmethod
    def create_error(
        cls, selector: ChaosSelector, patterns: Optional[List[str]] = None, **kwargs: Any
    ) -> "DNSChaos":
        """Respond to matching DNS lookups with a server failure."""
        return cls(selector=selector, action=DNSChaosAction.ERROR, patterns=patterns, **kwargs)

    @classmethod
    def create_random(
        cls, selector: ChaosSelector, patterns: Optional[List[str]] = None, **kwargs: Any
    ) -> "DNSChaos":
        """Return a synthetic address. Never connect to the returned address in a probe."""
        return cls(selector=selector, action=DNSChaosAction.RANDOM, patterns=patterns, **kwargs)
