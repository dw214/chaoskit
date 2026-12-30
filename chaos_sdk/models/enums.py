"""Enumerations for Chaos Mesh SDK."""

from enum import Enum


class ChaosMode(str, Enum):
    """Chaos experiment target selection mode."""

    ONE = "one"
    ALL = "all"
    FIXED = "fixed"
    FIXED_PERCENT = "fixed-percent"
    RANDOM_MAX_PERCENT = "random-max-percent"


class PodChaosAction(str, Enum):
    """Pod-level chaos experiment actions."""

    POD_FAILURE = "pod-failure"
    POD_KILL = "pod-kill"
    CONTAINER_KILL = "container-kill"


class NetworkChaosAction(str, Enum):
    """Network-level chaos experiment actions."""

    NETEM = "netem"
    DELAY = "delay"
    LOSS = "loss"
    DUPLICATE = "duplicate"
    CORRUPT = "corrupt"
    PARTITION = "partition"
    BANDWIDTH = "bandwidth"
    REORDER = "reorder"


class NetworkDirection(str, Enum):
    """Network traffic direction."""

    TO = "to"
    FROM = "from"
    BOTH = "both"


# User-facing experiment kinds in the upstream 2.8 series. This is a discovery
# list, independent of the SDK's typed models and its restricted cleanup scope.
CHAOS_KINDS = [
    "PodChaos",
    "NetworkChaos",
    "IOChaos",
    "StressChaos",
    "TimeChaos",
    "KernelChaos",
    "DNSChaos",
    "HTTPChaos",
    "JVMChaos",
    "AWSChaos",
    "GCPChaos",
    "AzureChaos",
    "BlockChaos",
    "PhysicalMachineChaos",
]
