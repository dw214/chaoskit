"""Kubernetes naming constraints shared by experiment metadata and target selectors."""

import re
from typing import Any, Optional

from pydantic import AfterValidator, Field
from typing_extensions import Annotated

_DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
_DNS_SUBDOMAIN = rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*"
_LABEL = r"[A-Za-z0-9](?:[-_.A-Za-z0-9]*[A-Za-z0-9])?"


def dns_label_field(*, serialization_alias: Optional[str] = None) -> Any:
    """Combine the wire alias and label constraints in one Field for Pydantic 2.0."""
    return Field(max_length=63, pattern=rf"^{_DNS_LABEL}$", serialization_alias=serialization_alias)


DNSLabel = Annotated[str, dns_label_field()]
NamespaceName = DNSLabel
LabelValue = Annotated[str, Field(max_length=63, pattern=rf"^(?:{_LABEL})?$")]


def _validate_resource_name(name: str) -> str:
    if len(name) > 253 or not re.fullmatch(_DNS_SUBDOMAIN, name):
        raise ValueError("A Kubernetes resource name must be a DNS subdomain")
    return name


def _validate_key(key: str) -> str:
    prefix, separator, name = key.rpartition("/")
    if separator and (len(prefix) > 253 or not re.fullmatch(_DNS_SUBDOMAIN, prefix)):
        raise ValueError("A label or annotation prefix must be a DNS subdomain")
    if len(name) > 63 or not re.fullmatch(_LABEL, name):
        raise ValueError("Invalid Kubernetes label or annotation name")
    return key


ResourceName = Annotated[str, AfterValidator(_validate_resource_name)]
LabelKey = Annotated[str, AfterValidator(_validate_key)]
