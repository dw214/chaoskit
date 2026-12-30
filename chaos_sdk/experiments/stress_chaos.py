"""CPU and memory stress experiments for Chaos Mesh."""

import re
from decimal import Decimal
from typing import Any, ClassVar, Dict, List, Optional

from pydantic import AfterValidator, Field, field_validator, model_validator
from typing_extensions import Annotated

from chaos_sdk.experiments._container import ContainerChaos
from chaos_sdk.experiments._params import CRDInteger, ExperimentParams
from chaos_sdk.models.selector import ChaosSelector
from chaos_sdk.utils import parse_duration


def _validate_argument(value: str) -> str:
    if not value.strip() or "\x00" in value:
        raise ValueError("Stress arguments must be non-blank and contain no NUL characters")
    return value


_Argument = Annotated[str, AfterValidator(_validate_argument)]
_GO_BOOLEANS = frozenset("0 1 t T f F true false True False TRUE FALSE".split())


class CPUStressor(ExperimentParams):
    """Allocate CPU workers, optionally limiting each worker's percentage load."""

    workers: CRDInteger = Field(default=1, ge=1, le=8192)
    load: Optional[CRDInteger] = Field(default=None, ge=0, le=100)
    options: Optional[List[_Argument]] = None


class _MemoryArguments(ExperimentParams):
    """Arguments accepted both as structured fields and as memStress flags."""

    workers: CRDInteger = Field(default=1, ge=1, le=8192)
    size: Optional[str] = None
    time: Optional[str] = None

    @field_validator("size")
    @classmethod
    def validate_size(cls, size: Optional[str]) -> Optional[str]:
        if size is None:
            return None
        if size.endswith("%"):
            if not re.fullmatch(r"[0-9]+%", size) or not 1 <= int(size[:-1]) <= 100:
                raise ValueError("Memory percentage must be an integer from 1% to 100%")
            return size

        # Chaos Mesh uses go-humanize. MB and MiB have different multipliers.
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([kmgtpe]i?)?b?", size.lower())
        if not match:
            raise ValueError("Expected a byte count, a size such as 16MiB, or a percentage")
        number, unit = match.groups()
        count = Decimal(number)
        if unit:
            base = 1024 if unit.endswith("i") else 1000
            count *= base ** ("kmgtpe".index(unit[0]) + 1)
        if not 1 <= count < 2**64:
            raise ValueError("Memory size must be a positive 64-bit byte count")
        return size

    @field_validator("time")
    @classmethod
    def validate_time(cls, time: Optional[str]) -> Optional[str]:
        if time is not None and parse_duration(time) <= 0:
            raise ValueError("Memory growth time must be positive")
        return time


def _memory_overrides(options: List[str]) -> Dict[str, str]:
    """Mirror memStress's whitespace splitting and last-flag-wins semantics."""
    tokens = iter(" ".join(options).split())
    overrides: Dict[str, str] = {}
    for token in tokens:
        match = re.fullmatch(r"--?(size|workers|time|client)(?:=(.*))?", token)
        if not match:
            raise ValueError(f"Unexpected memStress argument {token!r}")
        flag, value = match.groups()
        if flag == "client":
            # Go flag treats a standalone boolean flag as true.
            if value is not None and value not in _GO_BOOLEANS:
                raise ValueError("Invalid boolean value for memStress --client")
            continue
        if value is None:
            value = next(tokens, None)
        if value is None:
            raise ValueError(f"Missing value for memStress --{flag}")
        overrides[flag] = value
    return overrides


class MemoryStressor(_MemoryArguments):
    """Set a memory limit per worker. The optional growth time requires Chaos Mesh 2.8.9+."""

    oom_score_adj: Optional[CRDInteger] = Field(
        default=None, ge=-1000, le=1000, serialization_alias="oomScoreAdj"
    )
    options: Optional[List[_Argument]] = None

    @model_validator(mode="after")
    def validate_effective_size(self) -> "MemoryStressor":
        overrides = _MemoryArguments.model_validate(_memory_overrides(self.options or []))
        if self.size is None and overrides.size is None:
            raise ValueError("Set a memory size explicitly or supply --size in options")
        return self


class Stressors(ExperimentParams):
    """Apply one or both structured stressors to the same containers."""

    cpu: Optional[CPUStressor] = None
    memory: Optional[MemoryStressor] = None

    @model_validator(mode="after")
    def validate_stressors(self) -> "Stressors":
        if self.cpu is None and self.memory is None:
            raise ValueError("Stressors requires cpu or memory")
        return self


class StressChaos(ContainerChaos):
    """Select structured stressors or the experimental raw stress-ng syntax."""

    kind: ClassVar[str] = "StressChaos"

    stressors: Optional[Stressors] = None
    stressng_stressors: Optional[_Argument] = Field(
        default=None, serialization_alias="stressngStressors"
    )

    @model_validator(mode="after")
    def validate_source(self) -> "StressChaos":
        if (self.stressors is None) == (self.stressng_stressors is None):
            raise ValueError("Specify exactly one of stressors and stressng_stressors")
        return self

    @staticmethod
    def admission_requirements(spec: Dict[str, Any]) -> Dict[str, Any]:
        # Before 2.8.9 Kubernetes can silently prune time, turning a ramp into
        # an immediate allocation. Verify the exact requested growth interval.
        memory = (spec.get("stressors") or {}).get("memory") or {}
        return {"stressors.memory.time": memory["time"]} if "time" in memory else {}

    @staticmethod
    def injection_error(spec: Dict[str, Any], status: Dict[str, Any]) -> Optional[str]:
        # Some 2.8 controllers accept raw input but send two empty arguments
        # to the daemon. The returned instance contains timestamps but no UID.
        instances = status.get("instances") or {}
        if spec.get("stressngStressors"):
            if not instances or any(
                not (item and (item.get("uid") or item.get("memoryUid")))
                for item in instances.values()
            ):
                return "stressngStressors started no worker on a target. Use structured stressors"
        else:
            stressors = spec.get("stressors") or {}
            for stressor, field in (("cpu", "uid"), ("memory", "memoryUid")):
                if stressor in stressors and (
                    not instances
                    or any(not item or not item.get(field) for item in instances.values())
                ):
                    return f"Missing {stressor} stress instance on a selected target"
        return None

    @classmethod
    def create_cpu(
        cls,
        selector: ChaosSelector,
        workers: int = 1,
        load: Optional[int] = 50,
        options: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> "StressChaos":
        """Apply a percentage load per CPU worker."""
        cpu = CPUStressor(workers=workers, load=load, options=options)
        return cls(selector=selector, stressors=Stressors(cpu=cpu), **kwargs)

    @classmethod
    def create_memory(
        cls,
        selector: ChaosSelector,
        size: Optional[str] = "16MiB",
        workers: int = 1,
        options: Optional[List[str]] = None,
        oom_score_adj: Optional[int] = None,
        time: Optional[str] = None,
        **kwargs: Any,
    ) -> "StressChaos":
        """Allocate a bounded amount of memory, optionally growing to it over time."""
        memory = MemoryStressor(
            workers=workers, size=size, options=options, oom_score_adj=oom_score_adj, time=time
        )
        return cls(selector=selector, stressors=Stressors(memory=memory), **kwargs)

    @classmethod
    def create_combined(
        cls,
        selector: ChaosSelector,
        cpu: CPUStressor,
        memory: MemoryStressor,
        **kwargs: Any,
    ) -> "StressChaos":
        """Apply CPU and memory pressure in a single experiment."""
        if cpu is None or memory is None:
            raise ValueError("Combined stress requires both cpu and memory")
        return cls(selector=selector, stressors=Stressors(cpu=cpu, memory=memory), **kwargs)

    @classmethod
    def create_raw(
        cls, selector: ChaosSelector, stressng_stressors: str, **kwargs: Any
    ) -> "StressChaos":
        """Render experimental stress-ng arguments.

        Some Chaos Mesh controllers admit this field without generating load.
        Prefer structured stressors and verify actual resource consumption.
        """
        return cls(selector=selector, stressng_stressors=stressng_stressors, **kwargs)
