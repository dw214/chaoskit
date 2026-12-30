"""Validated, immutable per-client settings and backwards-compatible process defaults."""

import math
import re
import threading
from dataclasses import dataclass, field, fields, replace
from typing import Any, Optional


def validate_seconds(name: str, value: float, *, allow_zero: bool = False) -> float:
    """Validate before making a request or starting a polling loop."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
        or (value == 0 and not allow_zero)
    ):
        bound = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{name} must be a finite {bound} number of seconds")
    return value


@dataclass(frozen=True)
class ChaosSettings:
    """Settings for one client. Timeouts and backoff intervals are in seconds."""

    api_group: str = "chaos-mesh.org"
    api_version: str = "v1alpha1"
    retry_max_attempts: int = 3
    retry_backoff_multiplier: float = 1.0
    retry_min_wait: float = 1.0
    retry_max_wait: float = 10.0
    poll_interval: float = 2.0
    wait_timeout: float = 60.0
    request_timeout: float = 10.0
    kubeconfig_path: Optional[str] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        for name in ("api_group", "api_version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", value):
                raise ValueError(f"Invalid {name}")
        if type(self.retry_max_attempts) is not int or self.retry_max_attempts < 1:
            raise ValueError("retry_max_attempts must be a positive integer")
        for name in ("retry_min_wait", "retry_max_wait", "retry_backoff_multiplier"):
            validate_seconds(name, getattr(self, name), allow_zero=True)
        if self.retry_max_wait < self.retry_min_wait:
            raise ValueError("retry_max_wait must be at least retry_min_wait")
        for name in ("poll_interval", "wait_timeout", "request_timeout"):
            validate_seconds(name, getattr(self, name))
        if self.kubeconfig_path is not None and (
            not isinstance(self.kubeconfig_path, str) or not self.kubeconfig_path.strip()
        ):
            raise ValueError("kubeconfig_path must be a non-empty path or None")


_SETTING_NAMES = frozenset(item.name for item in fields(ChaosSettings))


class ChaosConfig:
    """Process defaults. Use ChaosSettings for independent, concurrent clients."""

    _instance: Optional["ChaosConfig"] = None
    _lock = threading.Lock()
    _settings = ChaosSettings()

    def __new__(cls, **kwargs: Any) -> "ChaosConfig":
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
            return cls._instance

    def __init__(self, **kwargs: Any) -> None:
        if kwargs:
            self.update(**kwargs)

    @classmethod
    def get_instance(cls) -> "ChaosConfig":
        return cls()

    @classmethod
    def reset(cls) -> None:
        """Restore defaults without invalidating references held by other modules."""
        with cls._lock:
            cls._settings = ChaosSettings()

    def snapshot(self) -> ChaosSettings:
        with self._lock:
            return self._settings

    def update(self, **kwargs: Any) -> None:
        """Validate the entire update before publishing it to other threads."""
        unknown = kwargs.keys() - _SETTING_NAMES
        if unknown:
            raise ValueError(f"Unknown configuration keys: {', '.join(sorted(unknown))}")
        with self._lock:
            type(self)._settings = replace(self._settings, **kwargs)

    def __getattr__(self, key: str) -> Any:
        if key not in _SETTING_NAMES:
            raise AttributeError(key)
        return getattr(self.snapshot(), key)

    def __setattr__(self, key: str, value: Any) -> None:
        if key not in _SETTING_NAMES:
            raise AttributeError(key)
        self.update(**{key: value})

    def __repr__(self) -> str:
        return f"ChaosConfig({self.snapshot()!r})"


config = ChaosConfig.get_instance()
