"""Typed experiments supported by the SDK."""

from typing import Any, Dict, Optional, Type

from chaos_sdk.experiments.block_chaos import BlockChaos, BlockChaosAction, BlockDelayParams
from chaos_sdk.experiments.dns_chaos import DNSChaos, DNSChaosAction
from chaos_sdk.experiments.http_chaos import (
    HTTPChaos,
    HTTPChaosTarget,
    HTTPChaosTLS,
    HTTPPatchActions,
    HTTPPatchBodyAction,
    HTTPReplaceActions,
)
from chaos_sdk.experiments.io_chaos import (
    IOAttrOverride,
    IOChaos,
    IOChaosAction,
    IOFileType,
    IOFilling,
    IOMethod,
    IOMistake,
    IOTimespec,
)
from chaos_sdk.experiments.jvm_chaos import JVMChaos, JVMChaosAction
from chaos_sdk.experiments.network_chaos import (
    NetworkBandwidthParams,
    NetworkChaos,
    NetworkCorruptParams,
    NetworkDelayParams,
    NetworkDuplicateParams,
    NetworkLossParams,
    NetworkPartitionParams,
    NetworkRateParams,
    NetworkReorderParams,
)
from chaos_sdk.experiments.pod_chaos import PodChaos
from chaos_sdk.experiments.stress_chaos import CPUStressor, MemoryStressor, StressChaos, Stressors
from chaos_sdk.experiments.time_chaos import ClockID, TimeChaos
from chaos_sdk.models.base import BaseChaos

_MODELS: Dict[str, Type[BaseChaos]] = {
    model.kind: model
    for model in (
        PodChaos,
        NetworkChaos,
        HTTPChaos,
        IOChaos,
        StressChaos,
        DNSChaos,
        TimeChaos,
        JVMChaos,
        BlockChaos,
    )
}
SUPPORTED_KINDS = tuple(_MODELS)


def injection_error(kind: str, spec: Dict[str, Any], status: Dict[str, Any]) -> Optional[str]:
    """Resolve lifecycle checks even for immutable references and refreshed clients."""
    model = _MODELS.get(kind)
    return model.injection_error(spec, status) if model else None


__all__ = [
    "SUPPORTED_KINDS",
    "BlockChaos",
    "BlockChaosAction",
    "BlockDelayParams",
    "DNSChaos",
    "DNSChaosAction",
    "IOAttrOverride",
    "IOChaos",
    "IOChaosAction",
    "IOFileType",
    "IOFilling",
    "IOMethod",
    "IOMistake",
    "IOTimespec",
    "JVMChaos",
    "JVMChaosAction",
    "CPUStressor",
    "MemoryStressor",
    "StressChaos",
    "Stressors",
    "ClockID",
    "TimeChaos",
    "HTTPChaos",
    "HTTPChaosTLS",
    "HTTPChaosTarget",
    "HTTPPatchActions",
    "HTTPPatchBodyAction",
    "HTTPReplaceActions",
    "NetworkBandwidthParams",
    "NetworkChaos",
    "NetworkCorruptParams",
    "NetworkDelayParams",
    "NetworkDuplicateParams",
    "NetworkLossParams",
    "NetworkPartitionParams",
    "NetworkRateParams",
    "NetworkReorderParams",
    "PodChaos",
]
