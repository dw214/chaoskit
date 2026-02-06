"""HTTPChaos experiment implementation."""

import base64
import logging
from enum import Enum
from typing import TYPE_CHECKING, Dict, List, Optional, Union

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from chaos_sdk.models.base import BaseChaos
from chaos_sdk.utils import validate_network_param_format

if TYPE_CHECKING:
    from chaos_sdk.models.selector import ChaosSelector

logger = logging.getLogger(__name__)


class HTTPChaosTarget(str, Enum):
    """HTTPChaos injection target."""

    REQUEST = "Request"
    RESPONSE = "Response"


class HTTPPatchBodyAction(BaseModel):
    """Patch body action for HTTPChaos."""

    type: str = Field(default="JSON")
    value: str = Field(...)

    @field_validator("type")
    @classmethod
    def validate_patch_type(cls, value: str) -> str:
        if value != "JSON":
            raise ValueError("patch.body.type currently only supports 'JSON'")
        return value


class HTTPPatchActions(BaseModel):
    """Patch actions for HTTPChaos."""

    headers: Optional[List[List[str]]] = Field(default=None)
    queries: Optional[List[List[str]]] = Field(default=None)
    body: Optional[HTTPPatchBodyAction] = Field(default=None)

    @field_validator("headers", "queries")
    @classmethod
    def validate_kv_pairs(
            cls, value: Optional[List[List[str]]], info: ValidationInfo
    ) -> Optional[List[List[str]]]:
        if value is None:
            return value

        for pair in value:
            if len(pair) != 2:
                raise ValueError(f"patch.{info.field_name} items must be [key, value]")
            if not pair[0] or not pair[1]:
                raise ValueError(f"patch.{info.field_name} key/value must not be empty")

        return value

    @model_validator(mode="after")
    def validate_not_empty(self) -> "HTTPPatchActions":
        if self.headers is None and self.queries is None and self.body is None:
            raise ValueError("patch requires at least one of headers, queries, or body")
        return self

    def to_crd_dict(self) -> Dict[str, object]:
        patch: Dict[str, object] = {}

        if self.headers is not None:
            patch["headers"] = self.headers
        if self.queries is not None:
            patch["queries"] = self.queries
        if self.body is not None:
            patch["body"] = self.body.model_dump(exclude_none=True)

        return patch


class HTTPReplaceActions(BaseModel):
    """Replace actions for HTTPChaos."""

    path: Optional[str] = Field(default=None)
    method: Optional[str] = Field(default=None)
    code: Optional[int] = Field(default=None, ge=100, le=599)
    body: Optional[Union[str, bytes]] = Field(default=None)
    queries: Optional[Dict[str, str]] = Field(default=None)
    headers: Optional[Dict[str, str]] = Field(default=None)

    @model_validator(mode="after")
    def validate_not_empty(self) -> "HTTPReplaceActions":
        if (
            self.path is None
            and self.method is None
            and self.code is None
            and self.body is None
            and self.queries is None
            and self.headers is None
        ):
            raise ValueError(
                "replace requires at least one of path, method, code, body, queries, or headers"
            )
        return self

    def to_crd_dict(self) -> Dict[str, object]:
        replace: Dict[str, object] = {}

        if self.path is not None:
            replace["path"] = self.path
        if self.method is not None:
            replace["method"] = self.method
        if self.code is not None:
            replace["code"] = self.code
        if self.body is not None:
            if isinstance(self.body, bytes):
                # Kubernetes byte fields are represented as base64 string in JSON payloads.
                replace["body"] = base64.b64encode(self.body).decode("ascii")
            else:
                replace["body"] = self.body
        if self.queries is not None:
            replace["queries"] = self.queries
        if self.headers is not None:
            replace["headers"] = self.headers

        return replace


class HTTPChaosTLS(BaseModel):
    """TLS settings for HTTPChaos."""

    secret_name: str = Field(...)
    secret_namespace: Optional[str] = Field(default=None)
    cert_name: str = Field(default="tls.crt")
    key_name: str = Field(default="tls.key")
    ca_name: str = Field(default="ca.crt")

    def to_crd_dict(self) -> Dict[str, str]:
        tls = {
            "secretName": self.secret_name,
            "certName": self.cert_name,
            "keyName": self.key_name,
            "caName": self.ca_name,
        }
        if self.secret_namespace is not None:
            tls["secretNamespace"] = self.secret_namespace
        return tls


class HTTPChaos(BaseChaos):
    """HTTP-level chaos experiment."""

    target: HTTPChaosTarget = Field(...)
    port: int = Field(..., ge=1, le=65535)

    path: Optional[str] = Field(default=None)
    method: Optional[str] = Field(default=None)
    code: Optional[int] = Field(default=None, ge=100, le=599)
    request_headers: Optional[Dict[str, str]] = Field(default=None)
    response_headers: Optional[Dict[str, str]] = Field(default=None)

    abort: Optional[bool] = Field(default=None)
    delay: Optional[str] = Field(default=None)
    replace: Optional[HTTPReplaceActions] = Field(default=None)
    patch: Optional[HTTPPatchActions] = Field(default=None)

    tls: Optional[HTTPChaosTLS] = Field(default=None)
    remote_cluster: Optional[str] = Field(default=None)

    @field_validator("delay")
    @classmethod
    def validate_delay(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        return validate_network_param_format(value, "delay")

    @model_validator(mode="after")
    def validate_actions(self) -> "HTTPChaos":
        has_action = any(
            [
                self.abort is True,
                self.delay is not None,
                self.replace is not None,
                self.patch is not None,
            ]
        )

        if not has_action:
            raise ValueError(
                "HTTPChaos requires at least one action: abort=True, delay, replace, or patch"
            )

        if self.target == HTTPChaosTarget.REQUEST and self.code is not None:
            raise ValueError("code selector is only valid when target='Response'")

        if self.target == HTTPChaosTarget.REQUEST and self.response_headers is not None:
            raise ValueError("response_headers is only valid when target='Response'")

        return self

    def _build_action_spec(self) -> Dict[str, object]:
        spec: Dict[str, object] = {
            "target": self.target.value,
            "port": self.port,
        }

        if self.path is not None:
            spec["path"] = self.path
        if self.method is not None:
            spec["method"] = self.method
        if self.code is not None:
            spec["code"] = self.code
        if self.request_headers is not None:
            spec["request_headers"] = self.request_headers
        if self.response_headers is not None:
            spec["response_headers"] = self.response_headers

        if self.abort is True:
            spec["abort"] = True
        if self.delay is not None:
            spec["delay"] = self.delay
        if self.replace is not None:
            spec["replace"] = self.replace.to_crd_dict()
        if self.patch is not None:
            spec["patch"] = self.patch.to_crd_dict()

        if self.tls is not None:
            spec["tls"] = self.tls.to_crd_dict()
        if self.remote_cluster is not None:
            spec["remoteCluster"] = self.remote_cluster

        return spec

    @classmethod
    def create_abort(
            cls,
            selector: "ChaosSelector",
            port: int,
            target: HTTPChaosTarget = HTTPChaosTarget.REQUEST,
            duration: Optional[str] = "30s",
            **kwargs
    ) -> "HTTPChaos":
        """Create HTTP abort chaos."""
        return cls(
            selector=selector,
            target=target,
            port=port,
            abort=True,
            duration=duration,
            **kwargs
        )

    @classmethod
    def create_delay(
            cls,
            selector: "ChaosSelector",
            port: int,
            delay: str = "10s",
            target: HTTPChaosTarget = HTTPChaosTarget.REQUEST,
            duration: Optional[str] = "30s",
            **kwargs
    ) -> "HTTPChaos":
        """Create HTTP delay chaos."""
        return cls(
            selector=selector,
            target=target,
            port=port,
            delay=delay,
            duration=duration,
            **kwargs
        )

    @classmethod
    def create_replace(
            cls,
            selector: "ChaosSelector",
            port: int,
            replace: HTTPReplaceActions,
            target: HTTPChaosTarget = HTTPChaosTarget.REQUEST,
            duration: Optional[str] = "30s",
            **kwargs
    ) -> "HTTPChaos":
        """Create HTTP replace chaos."""
        return cls(
            selector=selector,
            target=target,
            port=port,
            replace=replace,
            duration=duration,
            **kwargs
        )

    @classmethod
    def create_patch(
            cls,
            selector: "ChaosSelector",
            port: int,
            patch: HTTPPatchActions,
            target: HTTPChaosTarget = HTTPChaosTarget.REQUEST,
            duration: Optional[str] = "30s",
            **kwargs
    ) -> "HTTPChaos":
        """Create HTTP patch chaos."""
        return cls(
            selector=selector,
            target=target,
            port=port,
            patch=patch,
            duration=duration,
            **kwargs
        )
