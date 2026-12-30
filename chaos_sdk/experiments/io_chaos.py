"""File-system faults scoped to a container's volume mount."""

import re
from enum import Enum
from typing import Any, ClassVar, List, Optional

from pydantic import BeforeValidator, Field, StrictInt, field_validator, model_validator
from typing_extensions import Annotated

from chaos_sdk.experiments._container import ContainerChaos
from chaos_sdk.experiments._params import ExperimentParams
from chaos_sdk.models.selector import ChaosSelector
from chaos_sdk.utils import parse_duration


class IOChaosAction(str, Enum):
    LATENCY = "latency"
    FAULT = "fault"
    ATTR_OVERRIDE = "attrOverride"
    MISTAKE = "mistake"


class IOMethod(str, Enum):
    """Supported Toda file-system operations. IOCTL requires Chaos Mesh 2.8.10+."""

    LOOKUP = "LOOKUP"
    FORGET = "FORGET"
    GETATTR = "GETATTR"
    SETATTR = "SETATTR"
    READLINK = "READLINK"
    MKNOD = "MKNOD"
    MKDIR = "MKDIR"
    UNLINK = "UNLINK"
    RMDIR = "RMDIR"
    SYMLINK = "SYMLINK"
    RENAME = "RENAME"
    LINK = "LINK"
    OPEN = "OPEN"
    READ = "READ"
    WRITE = "WRITE"
    FLUSH = "FLUSH"
    RELEASE = "RELEASE"
    FSYNC = "FSYNC"
    OPENDIR = "OPENDIR"
    READDIR = "READDIR"
    RELEASEDIR = "RELEASEDIR"
    FSYNCDIR = "FSYNCDIR"
    STATFS = "STATFS"
    SETXATTR = "SETXATTR"
    GETXATTR = "GETXATTR"
    LISTXATTR = "LISTXATTR"
    REMOVEXATTR = "REMOVEXATTR"
    ACCESS = "ACCESS"
    CREATE = "CREATE"
    GETLK = "GETLK"
    SETLK = "SETLK"
    BMAP = "BMAP"
    IOCTL = "IOCTL"


class IOFileType(str, Enum):
    NAMED_PIPE = "namedPipe"
    CHAR_DEVICE = "charDevice"
    BLOCK_DEVICE = "blockDevice"
    DIRECTORY = "directory"
    REGULAR_FILE = "regularFile"
    SYMLINK = "symlink"
    SOCKET = "socket"


class IOFilling(str, Enum):
    ZERO = "zero"
    RANDOM = "random"


# Restrict unsigned attributes to the corresponding signed CRD wire formats.
_NonNegative32 = Annotated[StrictInt, Field(ge=0, lt=2**31)]
_NonNegative64 = Annotated[StrictInt, Field(ge=0, le=2**63 - 1)]


class IOTimespec(ExperimentParams):
    """Timestamp consumed by Toda as elapsed seconds and nanoseconds since epoch."""

    sec: _NonNegative64
    nsec: StrictInt = Field(ge=0, lt=1_000_000_000)


class IOAttrOverride(ExperimentParams):
    """Only specified attributes are replaced, including explicit zeros."""

    ino: Optional[_NonNegative64] = None
    size: Optional[_NonNegative64] = None
    blocks: Optional[_NonNegative64] = None
    atime: Optional[IOTimespec] = None
    mtime: Optional[IOTimespec] = None
    ctime: Optional[IOTimespec] = None
    kind: Optional[IOFileType] = None
    perm: Optional[StrictInt] = Field(default=None, ge=0, lt=2**16)
    nlink: Optional[_NonNegative32] = None
    uid: Optional[_NonNegative32] = None
    gid: Optional[_NonNegative32] = None
    rdev: Optional[_NonNegative32] = None

    @model_validator(mode="after")
    def require_override(self) -> "IOAttrOverride":
        if not any(value is not None for _, value in self):
            raise ValueError("attr must override at least one file attribute")
        return self


class IOMistake(ExperimentParams):
    """How many byte ranges to modify per operation and how to fill them."""

    filling: IOFilling
    max_occurrences: StrictInt = Field(ge=1, le=2**63 - 1, serialization_alias="maxOccurrences")
    max_length: StrictInt = Field(ge=1, le=2**63 - 1, serialization_alias="maxLength")


def _normalize_method(value: object) -> object:
    return value.upper() if isinstance(value, str) and value.isascii() else value


# Toda ignores invalid glob patterns, silently removing the path filter.
# Rust glob accepts single '*' wildcards, complete '**' components, and
# character classes with a mandatory first character after an optional '!'.
_GLOB_COMPONENT = re.compile(r"(?:[^*\[]|\*(?!\*)|\[(?:![\s\S]|[^!])[^\]]*\])*")
_PAYLOAD = {
    IOChaosAction.LATENCY: "delay",
    IOChaosAction.FAULT: "errno",
    IOChaosAction.ATTR_OVERRIDE: "attr",
    IOChaosAction.MISTAKE: "mistake",
}


class IOChaos(ContainerChaos):
    """Inject file I/O failures. Omitting percent affects every matching operation."""

    kind: ClassVar[str] = "IOChaos"
    action: IOChaosAction
    volume_path: str = Field(serialization_alias="volumePath")
    path: Optional[str] = None
    methods: Optional[List[Annotated[IOMethod, BeforeValidator(_normalize_method)]]] = Field(
        default=None, min_length=1
    )
    # Earlier 2.8 controllers can default an explicit zero to 100%.
    percent: Optional[StrictInt] = Field(default=None, ge=1, le=100)
    delay: Optional[str] = None
    errno: Optional[StrictInt] = Field(default=None, ge=1, lt=2**31)
    attr: Optional[IOAttrOverride] = None
    mistake: Optional[IOMistake] = None

    @field_validator("volume_path", "path")
    @classmethod
    def validate_absolute_path(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and (
            not value.startswith("/")
            or "//" in value
            or "\0" in value
            or {".", ".."} & set(value.split("/"))
        ):
            raise ValueError("Expected an absolute path without NUL, '//', '.' or '..' components")
        return value

    @field_validator("volume_path")
    @classmethod
    def validate_mount(cls, value: str) -> str:
        if any(char in value for char in "*?["):
            raise ValueError("volume_path must be a literal mount point")
        return value.rstrip("/") or "/"

    @field_validator("path")
    @classmethod
    def validate_glob(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and any(
            part != "**" and not _GLOB_COMPONENT.fullmatch(part) for part in value.split("/")
        ):
            raise ValueError("Invalid path glob, use '**' only as a complete path component")
        return value

    @field_validator("delay")
    @classmethod
    def validate_delay(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and parse_duration(value) <= 0:
            raise ValueError("IO latency delay must be positive")
        return value

    @model_validator(mode="after")
    def validate_action(self) -> "IOChaos":
        required = _PAYLOAD[self.action]
        supplied = {name for name in _PAYLOAD.values() if getattr(self, name) is not None}
        if supplied != {required}:
            raise ValueError(f"IOChaos {self.action.value} requires only the {required} payload")
        if self.path is not None and self.path != self.volume_path:
            if not self.path.startswith(self.volume_path.rstrip("/") + "/"):
                raise ValueError("path must refer to a file or glob within volume_path")
        if self.methods and len(self.methods) != len(set(self.methods)):
            raise ValueError("methods cannot contain duplicates")
        if self.action == IOChaosAction.ATTR_OVERRIDE and self.methods:
            raise ValueError("attrOverride ignores methods, use path to narrow the scope")
        if self.action == IOChaosAction.MISTAKE:
            if not self.methods or set(self.methods) - {IOMethod.READ, IOMethod.WRITE}:
                raise ValueError("mistake requires explicit methods limited to READ or WRITE")
        return self

    @classmethod
    def create_latency(
        cls, selector: ChaosSelector, volume_path: str, delay: str, **kwargs: Any
    ) -> "IOChaos":
        """Delay matching file operations on a volume mount."""
        return cls(
            selector=selector,
            volume_path=volume_path,
            action=IOChaosAction.LATENCY,
            delay=delay,
            **kwargs,
        )

    @classmethod
    def create_fault(
        cls, selector: ChaosSelector, volume_path: str, errno: int, **kwargs: Any
    ) -> "IOChaos":
        """Return a positive Unix error number for matching file operations."""
        return cls(
            selector=selector,
            volume_path=volume_path,
            action=IOChaosAction.FAULT,
            errno=errno,
            **kwargs,
        )

    @classmethod
    def create_attr_override(
        cls, selector: ChaosSelector, volume_path: str, attr: IOAttrOverride, **kwargs: Any
    ) -> "IOChaos":
        """Override file metadata returned for the selected paths."""
        return cls(
            selector=selector,
            volume_path=volume_path,
            action=IOChaosAction.ATTR_OVERRIDE,
            attr=attr,
            **kwargs,
        )

    @classmethod
    def create_mistake(
        cls,
        selector: ChaosSelector,
        volume_path: str,
        mistake: IOMistake,
        methods: List[IOMethod],
        **kwargs: Any,
    ) -> "IOChaos":
        """Alter read data or explicitly opt into potentially persistent write corruption."""
        return cls(
            selector=selector,
            volume_path=volume_path,
            action=IOChaosAction.MISTAKE,
            mistake=mistake,
            methods=methods,
            **kwargs,
        )
