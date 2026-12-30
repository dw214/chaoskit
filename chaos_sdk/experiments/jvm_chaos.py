"""JVMChaos models for Chaos Mesh v1alpha1."""

from enum import Enum
from typing import Any, ClassVar, Dict, Literal, Optional, Set

from pydantic import Field, field_validator, model_validator

from chaos_sdk.experiments._container import ContainerChaos
from chaos_sdk.experiments._params import CRDInteger
from chaos_sdk.models.selector import ChaosSelector


class JVMChaosAction(str, Enum):
    """Faults supported by the Chaos Mesh JVM agent."""

    LATENCY = "latency"
    RETURN = "return"
    EXCEPTION = "exception"
    STRESS = "stress"
    GC = "gc"
    RULE_DATA = "ruleData"
    MYSQL = "mysql"


_MemoryType = Literal["heap", "stack"]
_ConnectorVersion = Literal["5", "8"]
_SQLType = Literal["select", "insert", "update", "delete", "replace"]

# The controller gives raw ruleData precedence over every generated rule.
# Reject unrelated parameters so an experiment always runs its declared action.
_ACTION_FIELDS: Dict[JVMChaosAction, Set[str]] = {
    JVMChaosAction.LATENCY: {"class_name", "method", "latency"},
    JVMChaosAction.RETURN: {"class_name", "method", "return_value"},
    JVMChaosAction.EXCEPTION: {"class_name", "method", "exception"},
    JVMChaosAction.STRESS: {"cpu_count", "mem_type"},
    JVMChaosAction.GC: set(),
    JVMChaosAction.RULE_DATA: {"rule_data"},
    JVMChaosAction.MYSQL: {
        "mysql_connector_version",
        "database",
        "table",
        "sql_type",
        "latency",
        "exception",
    },
}
_ALL_ACTION_FIELDS = {name for fields in _ACTION_FIELDS.values() for name in fields}


def _check_literal(field: str, value: Optional[str]) -> None:
    # The controller interpolates these values between Java quotes verbatim.
    # It does not apply Java string escaping.
    if value and ('"' in value or "\\" in value):
        raise ValueError(f"{field} cannot contain double quotes or backslashes")


class JVMChaos(ContainerChaos):
    """Target a JVM agent in a selected container.

    The Kubernetes resource name is independent of the optional Byteman rule
    name. Omit the latter and the agent port to use the webhook's defaults.
    Only use trusted rule text, return expressions and exception constructors.
    """

    kind: ClassVar[str] = "JVMChaos"
    action: JVMChaosAction
    rule_name: Optional[str] = None
    port: Optional[CRDInteger] = Field(default=None, ge=1, le=65535)
    pid: Optional[CRDInteger] = Field(default=None, ge=1, le=2**31 - 1)

    class_name: Optional[str] = Field(default=None, serialization_alias="class")
    method: Optional[str] = None
    latency: Optional[CRDInteger] = Field(default=None, ge=1, le=2**63 - 1)
    return_value: Optional[str] = Field(default=None, serialization_alias="returnValue")
    exception: Optional[str] = None
    cpu_count: Optional[CRDInteger] = Field(
        default=None, ge=1, le=2**63 - 1, serialization_alias="cpuCount"
    )
    mem_type: Optional[_MemoryType] = Field(default=None, serialization_alias="memType")
    rule_data: Optional[str] = Field(default=None, pattern=r"\S", serialization_alias="ruleData")

    mysql_connector_version: Optional[_ConnectorVersion] = Field(
        default=None, serialization_alias="mysqlConnectorVersion"
    )
    database: Optional[str] = None
    table: Optional[str] = None
    sql_type: Optional[_SQLType] = Field(default=None, serialization_alias="sqlType")

    @field_validator(
        "rule_name", "class_name", "method", "return_value", "exception", "database", "table"
    )
    @classmethod
    def validate_rule_line(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and (not value.strip() or any(c in value for c in "\r\n\x00")):
            raise ValueError("Expected a non-blank, single-line value")
        return value

    @field_validator("rule_data")
    @classmethod
    def validate_rule_text(cls, value: Optional[str]) -> Optional[str]:
        if value and "\x00" in value:
            raise ValueError("rule_data cannot contain NUL")
        return value

    @model_validator(mode="after")
    def validate_action(self) -> "JVMChaos":
        supplied = {field for field in _ALL_ACTION_FIELDS if getattr(self, field) is not None}
        allowed = _ACTION_FIELDS[self.action]
        extra = supplied - allowed
        if extra:
            raise ValueError(f"{self.action.value} does not accept {', '.join(sorted(extra))}")

        if self.action == JVMChaosAction.STRESS:
            if len(supplied) != 1:
                raise ValueError("stress requires exactly one of cpu_count and mem_type")
            _check_literal("rule_name", self.rule_name)
        elif self.action == JVMChaosAction.MYSQL:
            if self.mysql_connector_version is None:
                raise ValueError("mysql requires mysql_connector_version")
            # The controller silently ignores latency when both are supplied.
            if (self.latency is None) == (self.exception is None):
                raise ValueError("mysql requires exactly one of latency and exception")
            for field in ("database", "table", "exception"):
                _check_literal(field, getattr(self, field))
        elif allowed - supplied:
            raise ValueError(
                f"{self.action.value} requires {', '.join(sorted(allowed - supplied))}"
            )
        return self

    def _build_action_spec(self) -> Dict[str, Any]:
        # A serialization alias here would shadow metadata.name in flat model dumps.
        spec = super()._build_action_spec()
        if "rule_name" in spec:
            spec["name"] = spec.pop("rule_name")
        return spec

    @classmethod
    def create_latency(
        cls,
        selector: ChaosSelector,
        class_name: str,
        method: str,
        latency: int = 1000,
        **kwargs: Any,
    ) -> "JVMChaos":
        """Delay the selected method by latency milliseconds."""
        return cls(
            selector=selector,
            action=JVMChaosAction.LATENCY,
            class_name=class_name,
            method=method,
            latency=latency,
            **kwargs,
        )

    @classmethod
    def create_return(
        cls, selector: ChaosSelector, class_name: str, method: str, return_value: str, **kwargs: Any
    ) -> "JVMChaos":
        """Return a Java expression from the selected method."""
        return cls(
            selector=selector,
            action=JVMChaosAction.RETURN,
            class_name=class_name,
            method=method,
            return_value=return_value,
            **kwargs,
        )

    @classmethod
    def create_exception(
        cls, selector: ChaosSelector, class_name: str, method: str, exception: str, **kwargs: Any
    ) -> "JVMChaos":
        """Raise a Java exception, given a constructor expression without 'new'."""
        return cls(
            selector=selector,
            action=JVMChaosAction.EXCEPTION,
            class_name=class_name,
            method=method,
            exception=exception,
            **kwargs,
        )

    @classmethod
    def create_stress(
        cls,
        selector: ChaosSelector,
        *,
        cpu_count: Optional[int] = None,
        mem_type: Optional[_MemoryType] = None,
        **kwargs: Any,
    ) -> "JVMChaos":
        """Choose either CPU stress or a heap/stack memory fault."""
        return cls(
            selector=selector,
            action=JVMChaosAction.STRESS,
            cpu_count=cpu_count,
            mem_type=mem_type,
            **kwargs,
        )

    @classmethod
    def create_gc(cls, selector: ChaosSelector, **kwargs: Any) -> "JVMChaos":
        """Trigger garbage collection."""
        return cls(selector=selector, action=JVMChaosAction.GC, **kwargs)

    @classmethod
    def create_rule_data(cls, selector: ChaosSelector, rule_data: str, **kwargs: Any) -> "JVMChaos":
        """Pass trusted Byteman rules verbatim to the agent."""
        return cls(
            selector=selector, action=JVMChaosAction.RULE_DATA, rule_data=rule_data, **kwargs
        )

    @classmethod
    def create_mysql(
        cls,
        selector: ChaosSelector,
        mysql_connector_version: _ConnectorVersion,
        *,
        latency: Optional[int] = None,
        exception: Optional[str] = None,
        database: Optional[str] = None,
        table: Optional[str] = None,
        sql_type: Optional[_SQLType] = None,
        **kwargs: Any,
    ) -> "JVMChaos":
        """Inject a delay in ms or a plain error message into matching Connector/J calls.

        Omitted database, table and statement filters match all values.
        """
        return cls(
            selector=selector,
            action=JVMChaosAction.MYSQL,
            mysql_connector_version=mysql_connector_version,
            latency=latency,
            exception=exception,
            database=database,
            table=table,
            sql_type=sql_type,
            **kwargs,
        )
