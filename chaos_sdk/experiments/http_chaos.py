"""HTTPChaos experiment implementation."""

import base64
import json
from enum import Enum
from typing import Any, ClassVar, Dict, List, Literal, NoReturn, Optional, Union

from pydantic import Field, field_validator, model_validator

from chaos_sdk.experiments._params import CRDInteger, ExperimentParams
from chaos_sdk.models.base import BaseChaos
from chaos_sdk.models.names import NamespaceName, ResourceName
from chaos_sdk.models.selector import ChaosSelector
from chaos_sdk.utils import parse_duration

_REQUEST_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "TRACE", "CONNECT"}


class HTTPChaosTarget(str, Enum):
    """HTTPChaos injection target."""

    REQUEST = "Request"
    RESPONSE = "Response"


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"Nonstandard JSON constant: {value}")


class HTTPPatchBodyAction(ExperimentParams):
    """A JSON Merge Patch, kept as a string on the wire."""

    type: Literal["JSON"] = "JSON"
    value: str

    @field_validator("value")
    @classmethod
    def validate_json(cls, value: str) -> str:
        json.loads(value, parse_constant=_reject_json_constant)
        return value


class HTTPPatchActions(ExperimentParams):
    """Patch actions preserve repeated headers and query parameters in order."""

    headers: Optional[List[List[str]]] = Field(default=None, min_length=1)
    queries: Optional[List[List[str]]] = Field(default=None, min_length=1)
    body: Optional[HTTPPatchBodyAction] = None

    @field_validator("headers", "queries")
    @classmethod
    def validate_kv_pairs(cls, value: Optional[List[List[str]]]) -> Optional[List[List[str]]]:
        for pair in value or []:
            if len(pair) != 2 or not pair[0].strip() or not pair[1]:
                raise ValueError("Each patch item must be a non-empty [key, value] pair")
        return value

    @model_validator(mode="after")
    def validate_not_empty(self) -> "HTTPPatchActions":
        if not (self.headers or self.queries or self.body):
            raise ValueError("patch requires at least one of headers, queries, or body")
        return self

    def to_crd_dict(self) -> Dict[str, object]:
        return self.model_dump(exclude_none=True)


class HTTPReplaceActions(ExperimentParams):
    """Replacement body input is raw bytes or plain text encoded as UTF-8."""

    path: Optional[str] = Field(default=None, min_length=1)
    method: Optional[str] = Field(default=None, min_length=1)
    code: Optional[CRDInteger] = Field(default=None, ge=100, le=599)
    body: Optional[Union[str, bytes]] = None
    queries: Optional[Dict[str, str]] = Field(default=None, min_length=1)
    headers: Optional[Dict[str, str]] = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_not_empty(self) -> "HTTPReplaceActions":
        if not any(value is not None for _, value in self):
            raise ValueError(
                "replace requires at least one of path, method, code, body, queries, or headers"
            )
        return self

    def to_crd_dict(self) -> Dict[str, object]:
        replace = self.model_dump(exclude={"body"}, exclude_none=True)
        if self.body is not None:
            # Kubernetes CustomObjectsApi sends JSON, where []byte is always base64.
            raw = self.body.encode("utf-8") if isinstance(self.body, str) else self.body
            replace["body"] = base64.b64encode(raw).decode("ascii")
        return replace


class HTTPChaosTLS(ExperimentParams):
    """Secret containing the proxy credentials for HTTPChaos."""

    secret_name: ResourceName
    secret_namespace: Optional[NamespaceName] = None
    cert_name: str = Field(default="tls.crt", min_length=1)
    key_name: str = Field(default="tls.key", min_length=1)
    ca_name: Optional[str] = Field(default="ca.crt", min_length=1)

    def to_crd_dict(self, default_namespace: str = "default") -> Dict[str, str]:
        tls = {
            "secretName": self.secret_name,
            "secretNamespace": self.secret_namespace or default_namespace,
            "certName": self.cert_name,
            "keyName": self.key_name,
        }
        if self.ca_name is not None:
            tls["caName"] = self.ca_name
        return tls


class HTTPChaos(BaseChaos):
    """HTTP-level chaos experiment."""

    kind: ClassVar[str] = "HTTPChaos"

    target: HTTPChaosTarget
    port: CRDInteger = Field(ge=1, le=65535)

    path: Optional[str] = Field(default=None, min_length=1)
    method: Optional[str] = Field(default=None, min_length=1)
    code: Optional[CRDInteger] = Field(default=None, ge=100, le=599)
    request_headers: Optional[Dict[str, str]] = Field(default=None, min_length=1)
    response_headers: Optional[Dict[str, str]] = Field(default=None, min_length=1)

    abort: Optional[bool] = None
    delay: Optional[str] = None
    replace: Optional[HTTPReplaceActions] = None
    patch: Optional[HTTPPatchActions] = None
    tls: Optional[HTTPChaosTLS] = None

    @field_validator("delay")
    @classmethod
    def validate_delay(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and parse_duration(value) <= 0:
            raise ValueError("HTTP delay must be positive")
        return value

    @model_validator(mode="after")
    def validate_actions(self) -> "HTTPChaos":
        if not (self.abort or self.delay or self.replace or self.patch):
            raise ValueError(
                "HTTPChaos requires at least one action: abort=True, delay, replace, or patch"
            )

        if self.target == HTTPChaosTarget.REQUEST:
            if self.method is not None and self.method not in _REQUEST_METHODS:
                raise ValueError(f"Unsupported HTTP request method: {self.method}")
            if self.code is not None or self.response_headers is not None:
                raise ValueError("code and response_headers require target='Response'")
            if self.replace and self.replace.code is not None:
                raise ValueError("replace.code requires target='Response'")
        else:
            if self.replace and (self.replace.method or self.replace.path or self.replace.queries):
                raise ValueError("replace.method, path, and queries require target='Request'")
            if self.patch and self.patch.queries:
                raise ValueError("patch.queries requires target='Request'")
        return self

    def _build_action_spec(self) -> Dict[str, Any]:
        # HTTPChaos uses snake_case for both header filters, unlike most CRD fields.
        spec = self.model_dump(
            mode="json",
            include={
                "target",
                "port",
                "path",
                "method",
                "code",
                "request_headers",
                "response_headers",
                "delay",
            },
            exclude_none=True,
        )
        if self.abort:
            spec["abort"] = True
        if self.replace:
            spec["replace"] = self.replace.to_crd_dict()
        if self.patch:
            spec["patch"] = self.patch.to_crd_dict()
        if self.tls:
            spec["tls"] = self.tls.to_crd_dict(default_namespace=self.namespace)
        return spec

    @classmethod
    def create_abort(
        cls,
        selector: ChaosSelector,
        port: int,
        target: HTTPChaosTarget = HTTPChaosTarget.REQUEST,
        duration: Optional[str] = "30s",
        **kwargs: Any,
    ) -> "HTTPChaos":
        """Create HTTP abort chaos."""
        return cls(
            selector=selector, target=target, port=port, abort=True, duration=duration, **kwargs
        )

    @classmethod
    def create_delay(
        cls,
        selector: ChaosSelector,
        port: int,
        delay: str = "10s",
        target: HTTPChaosTarget = HTTPChaosTarget.REQUEST,
        duration: Optional[str] = "30s",
        **kwargs: Any,
    ) -> "HTTPChaos":
        """Create HTTP delay chaos."""
        return cls(
            selector=selector, target=target, port=port, delay=delay, duration=duration, **kwargs
        )

    @classmethod
    def create_replace(
        cls,
        selector: ChaosSelector,
        port: int,
        replace: HTTPReplaceActions,
        target: HTTPChaosTarget = HTTPChaosTarget.REQUEST,
        duration: Optional[str] = "30s",
        **kwargs: Any,
    ) -> "HTTPChaos":
        """Create HTTP replace chaos."""
        return cls(
            selector=selector,
            target=target,
            port=port,
            replace=replace,
            duration=duration,
            **kwargs,
        )

    @classmethod
    def create_patch(
        cls,
        selector: ChaosSelector,
        port: int,
        patch: HTTPPatchActions,
        target: HTTPChaosTarget = HTTPChaosTarget.REQUEST,
        duration: Optional[str] = "30s",
        **kwargs: Any,
    ) -> "HTTPChaos":
        """Create HTTP patch chaos."""
        return cls(
            selector=selector, target=target, port=port, patch=patch, duration=duration, **kwargs
        )
