"""Naming, input validation and conservative cleanup of completed experiments."""

import logging
import re
import secrets
import time
from decimal import Decimal
from typing import TYPE_CHECKING, Dict, Optional, Sequence, Tuple, Union

from chaos_sdk.exceptions import CleanupError

if TYPE_CHECKING:
    from chaos_sdk.client import ChaosClient

logger = logging.getLogger(__name__)

MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
MANAGED_BY_VALUE = "chaos-sdk"
_DEFAULT_CLEANUP_KINDS = ("PodChaos", "NetworkChaos", "HTTPChaos")
_DURATION_PART = re.compile(r"([0-9]+(?:\.[0-9]+)?)(ns|us|µs|μs|ms|s|m|h)")
_NANOSECONDS = {
    "h": 3_600_000_000_000,
    "m": 60_000_000_000,
    "s": 1_000_000_000,
    "ms": 1_000_000,
    "us": 1_000,
    "µs": 1_000,
    "μs": 1_000,
    "ns": 1,
}


def generate_unique_name(prefix: str = "chaos") -> str:
    """Keep the kind and timestamp readable even in concurrent test batches."""
    return f"{prefix}-{int(time.time())}-{secrets.token_hex(8)}"


def parse_duration(duration: str) -> Union[int, float]:
    """Parse non-negative Go-style durations, preserving integer seconds when exact."""
    nanoseconds = 0
    position = 0
    while position < len(duration):
        part = _DURATION_PART.match(duration, position)
        if not part:
            raise ValueError(f"Invalid duration {duration!r}. Expected e.g. 30s, 1h30m or 0.5s")
        number, unit = part.groups()
        nanoseconds += int(Decimal(number) * _NANOSECONDS[unit])
        if nanoseconds > 2**63 - 1:
            raise ValueError("Invalid duration: exceeds the signed 64-bit nanosecond limit")
        position = part.end()
    if not position:
        raise ValueError("Empty duration")
    seconds, remainder = divmod(nanoseconds, _NANOSECONDS["s"])
    return nanoseconds / _NANOSECONDS["s"] if remainder else seconds


def validate_network_param_format(param: str, param_name: str = "parameter") -> str:
    """Network fields accept a single decimal value and unit."""
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:ns|us|ms|s|m|h)", param):
        raise ValueError(f"Invalid {param_name} {param!r}. Expected e.g. 100us, 1.5ms or 1s")
    parse_duration(param)
    return param


def validate_percentage(value: str, param_name: str = "parameter") -> str:
    """Validate decimal percentages without accepting Python-only float syntax."""
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value)
        or Decimal(value) > 100
    ):
        raise ValueError(f"Invalid {param_name} {value!r}. Expected a number between 0 and 100")
    return value


def _cleanup_scope(kinds: Sequence[str]) -> Tuple[str, ...]:
    # Experiments depend on duration parsing here. Resolve their registry only
    # when cleanup is requested, then freeze the scope before any API call.
    from chaos_sdk.experiments import SUPPORTED_KINDS

    scope = tuple(kinds)
    unique = set(scope)
    if not scope or len(unique) != len(scope) or not unique.issubset(SUPPORTED_KINDS):
        raise ValueError(f"kinds must contain distinct names from {SUPPORTED_KINDS}")
    return scope


def cleanup_orphaned_experiments(
    client: "ChaosClient",
    namespace: str = "default",
    label_selector: Optional[str] = None,
    dry_run: bool = True,
    *,
    kinds: Sequence[str] = _DEFAULT_CLEANUP_KINDS,
) -> int:
    """Preview or remove SDK-owned, stopped and fully recovered resources.

    An additional label selector can only narrow the scope. A live experiment
    cannot safely be inferred to be orphaned from its age or its name alone.
    The default retains the original three kinds and their RBAC requirements.
    Pass a subset or chaos_sdk.SUPPORTED_KINDS explicitly to inspect newer kinds.
    """
    selector = f"{MANAGED_BY_LABEL}={MANAGED_BY_VALUE}"
    if label_selector:
        selector += f",{label_selector}"
    count = 0
    failures: Dict[str, Exception] = {}
    for kind in _cleanup_scope(kinds):
        try:
            experiments = client.list_chaos_resources(
                kind=kind, namespace=namespace, label_selector=selector
            )
        except Exception as error:
            failures[f"{namespace}/{kind}"] = error
            continue

        for resource in experiments:
            metadata = resource.get("metadata") or {}
            name = metadata.get("name")
            status = resource.get("status") or {}
            if (
                not name
                or metadata.get("namespace") != namespace
                or metadata.get("deletionTimestamp")
                or (metadata.get("labels") or {}).get(MANAGED_BY_LABEL) != MANAGED_BY_VALUE
                or (status.get("experiment") or {}).get("desiredPhase") != "Stop"
                or not any(
                    item.get("type") == "AllRecovered" and item.get("status") == "True"
                    for item in status.get("conditions") or []
                )
            ):
                continue
            key = f"{namespace}/{kind}/{name}"
            if dry_run:
                logger.info("Would delete recovered experiment %s", key)
            else:
                try:
                    uid = metadata.get("uid")
                    version = metadata.get("resourceVersion")
                    if not uid or not version:
                        raise ValueError(f"Cannot verify UID and resourceVersion for {key}")
                    client.delete_chaos_resource(
                        kind, namespace, name, uid=uid, resource_version=version
                    )
                except Exception as error:
                    failures[key] = error
                    continue
            count += 1

    if failures:
        raise CleanupError(failures)
    return count
