"""Print six independent manifests locally. This script never contacts Kubernetes."""

import json
from typing import Any, Dict, List

from chaos_sdk import (
    BaseChaos,
    BlockChaos,
    ChaosSelector,
    DNSChaos,
    IOChaos,
    IOMethod,
    JVMChaos,
    StressChaos,
    TimeChaos,
)


def examples() -> List[BaseChaos]:
    namespace = "chaos-lab"
    scope: Dict[str, Any] = {
        "namespace": namespace,
        "selector": ChaosSelector.from_pods(namespace, ["worker-0"]),
        "container_names": ["worker"],
        "duration": "30s",
    }
    return [
        IOChaos.create_latency(
            volume_path="/data",
            path="/data/probe",
            methods=[IOMethod.READ],
            delay="150ms",
            percent=100,
            **scope,
        ),
        StressChaos.create_cpu(workers=1, load=25, **scope),
        DNSChaos.create_error(patterns=["backend.chaos-lab.svc.cluster.local"], **scope),
        TimeChaos.create_offset(time_offset="-30s", **scope),
        JVMChaos.create_latency(class_name="JvmProbe", method="target", latency=250, **scope),
        # Use only a dedicated, disposable block device with chaos-driver installed.
        BlockChaos.create_delay(volume_name="scratch", latency="50ms", **scope),
    ]


if __name__ == "__main__":
    print(json.dumps([experiment.to_crd() for experiment in examples()], indent=2))
