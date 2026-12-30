# Chaos SDK for Chaos Mesh

`chaos-sdk` provides typed Python models for nine Chaos Mesh experiment kinds,
a Kubernetes client and a context manager for use in tests. The import name is
`chaos_sdk`. Python 3.8+ is supported. Use a maintained Python release for new runners.

## Install

From this checkout, install the development version in a dedicated environment.

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
```

For a released version, use `python -m pip install chaos-sdk`. The examples below
describe the checkout. See the [migration notes](docs/MIGRATION.md) before upgrading a runner.
The [fault inventory](docs/FAULTS.zh-CN.md) and [CSV catalog](docs/faults-2.8.csv)
distinguish typed SDK experiments from the other upstream kinds.
See the [container fault guide](docs/CONTAINER_FAULTS.zh-CN.md) for prerequisites,
version limits, verification and recovery checks.

## Preview the scope

Rendering a manifest is local. This example delays traffic from one Pod to
one peer. The resource and both Pods are in the same test namespace.

```python
import json
from chaos_sdk import ChaosSelector, NetworkChaos, NetworkDirection

namespace = "chaos-lab"
probe = ChaosSelector.from_pods(namespace, ["probe"])
server = ChaosSelector.from_pods(namespace, ["server"])
delay = NetworkChaos.create_delay(
    selector=probe,
    namespace=namespace,
    target=server,
    direction=NetworkDirection.TO,
    latency="150ms",
    jitter="0ms",
    duration="30s",
)
print(json.dumps(delay.to_crd(), indent=2))
```

- `namespace` sets where Kubernetes stores the experiment. It defaults to `default`.
  The selector determines which Pods receive the fault. Set both explicitly.
- A namespace-only selector covers the namespace. A label selector accepts
  `ChaosSelector.from_labels({"app": "web"}, [namespace])`. Inspect the selected
  Pods before running a fault. [Chaos Mesh ignores other filters when explicit
  Pods are supplied](https://chaos-mesh.org/docs/define-chaos-experiment-scope/).
- The source mode defaults to `one`. Use `mode="all"` to target every match or
  `mode="fixed", value="2"` for a count. The percentage modes `fixed-percent`
  and `random-max-percent` take an integer string from `"1"` to `"100"`.
- Network peers default to `target_mode="all"`. For a subset, set
  `target_mode="fixed", target_value="1"`. Check that the peer selector resolves
  to the intended Pods. An empty or stale peer set can give unexpected traffic rules.

## Check admission and inject

Use an isolated cluster with [Chaos Mesh installed](https://chaos-mesh.org/docs/production-installation-using-helm/).
The integration suite exercises the 2.8.x CRDs. Set `LAB_KUBECONFIG` to the
dedicated cluster's kubeconfig. Continue with the `delay` object from above.

```python
import os
from chaos_sdk import ChaosController, ChaosSettings

settings = ChaosSettings(
    kubeconfig_path=os.environ["LAB_KUBECONFIG"],
    request_timeout=5,
    poll_interval=0.5,
    wait_timeout=20,
)

with ChaosController(settings=settings) as controller:
    admitted = controller.manager.dry_run(delay)
    print(admitted["spec"])
```

[Server-side dry-run](https://kubernetes.io/docs/reference/using-api/api-concepts/#dry-run)
runs admission without storing the experiment. It requires create permission.
It cannot confirm Pod selection or a change in application behavior.

The following block **injects a real fault**. Check application behavior during
the block and again after cleanup.

```python
with ChaosController(settings=settings) as controller:
    controller.inject(delay)
    # Measure traffic from probe to server, and to an unaffected peer.
```

`inject()` waits for Chaos Mesh to report `AllInjected`. To also require evidence
from the workload, pass `verify_effect` a zero-argument function that returns
`True` only when the intended effect is visible. Use short timeouts in that
function. The [operations guide](docs/OPERATIONS.md) shows an HTTP example.
With `wait=False`, call
`controller.manager.wait_for_injection(delay, timeout=20)` when ready.
`controller.remove(delay)` lifts a fault early. Context exit attempts remaining
deletions in reverse order and checks each resource disappears.

A process killed before cleanup cannot run the context manager. Set a finite
`duration` on ongoing faults and monitor the experiment from outside the runner.
If a named create is interrupted by Ctrl+C or `SystemExit`, context exit can
use the original request ID to check ownership before cleanup.
Deleting a one-shot kill cannot restore a deleted Pod. A workload controller
must replace it. See [operations and failure handling](docs/OPERATIONS.md).

## Experiment factories

The following calls only build models, using the selectors from the preview.

```python
from chaos_sdk import HTTPChaos, HTTPChaosTarget, HTTPReplaceActions, PodChaos
from chaos_sdk import NetworkDelayParams, NetworkLossParams

PodChaos.pod_failure(server, namespace=namespace, duration="30s")
PodChaos.pod_kill(server, namespace=namespace, grace_period=5)
PodChaos.container_kill(server, ["nginx"], namespace=namespace)

NetworkChaos.create_partition(
    probe, target=server, direction="both", namespace=namespace, duration="30s"
)
NetworkChaos.create_loss(
    probe, loss="10", external_targets=["192.0.2.1"], namespace=namespace, duration="20s"
)
NetworkChaos.create_netem(
    probe, target=server, namespace=namespace, duration="20s",
    delay=NetworkDelayParams(latency="100ms"),
    loss=NetworkLossParams(loss="2.5"),
)
NetworkChaos.create_bandwidth(
    probe, rate="1mbps", limit=1000, buffer=10000, namespace=namespace, duration="30s"
)

HTTPChaos.create_abort(server, port=80, namespace=namespace, duration="20s")
HTTPChaos.create_delay(server, port=80, delay="500ms", namespace=namespace)
HTTPChaos.create_replace(
    server, port=80, namespace=namespace, target=HTTPChaosTarget.RESPONSE,
    replace=HTTPReplaceActions(code=503, body="Service temporarily unavailable"),
)
```

For external-only partitions, omit `target` and supply a nonempty `external_targets`
list. For packet reordering, provide `NetworkReorderParams` inside
`NetworkDelayParams`. HTTP replacement bodies accept bytes or plain text.

### File I/O, pressure, DNS, clocks, JVM and block devices

These examples render locally. Choose a single experiment and review the target,
container, duration and [prerequisites](docs/CONTAINER_FAULTS.zh-CN.md) before admission.

```python
from chaos_sdk import (
    BlockChaos, DNSChaos, IOChaos, IOMethod, JVMChaos, StressChaos, TimeChaos,
)

scope = dict(selector=probe, namespace=namespace, container_names=["app"], duration="30s")
io_delay = IOChaos.create_latency(
    volume_path="/data", path="/data/probe", methods=[IOMethod.READ],
    delay="150ms", percent=100, **scope
)
cpu = StressChaos.create_cpu(workers=1, load=25, **scope)
dns = DNSChaos.create_error(patterns=["backend.chaos-lab.svc.cluster.local"], **scope)
clock = TimeChaos.create_offset(time_offset="-30s", **scope)
jvm = JVMChaos.create_latency(class_name="JvmProbe", method="target", latency=250, **scope)
block = BlockChaos.create_delay(volume_name="scratch", latency="50ms", **scope)
print(io_delay.to_crd()["spec"])
```

- These six models default to 30 seconds. Specify the container explicitly on a
  multi-container Pod. DNS can affect other containers sharing the same Pod network.
- Use structured CPU and memory stressors. Some 2.8 controllers acknowledge raw
  stress-ng input with no running worker. The SDK checks instance IDs and rejects
  that outcome during the injection wait. Memory growth time requires 2.8.9+
  and triggers an additional server-side dry-run before creation.
- Use disposable files for IOChaos. A write mistake can permanently alter data.
  A BlockChaos volume name selects an underlying device. Use a dedicated test
  device and verify its scheduler after removal. Never target a shared or root disk.

## Use an existing Kubernetes client

A runner that has already discovered the target Pods can reuse the authenticated
`ApiClient`. The caller retains ownership of that client and its transport settings.

```python
from kubernetes import config
from chaos_sdk import ChaosClient

with config.new_client_from_config(
    config_file=os.environ["LAB_KUBECONFIG"], persist_config=False
) as api:
    with ChaosController(client=ChaosClient(api_client=api)) as controller:
        controller.manager.dry_run(delay)
```

An explicit kubeconfig takes precedence over in-cluster discovery. With no explicit
credentials, the SDK tries in-cluster configuration and then the default kubeconfig.
For parallel tests, use one controller and one immutable `ChaosSettings` per scope.
`ChaosConfig.get_instance().update(...)` sets process defaults for future clients.

## Examples and tests

The first three scripts print JSON by default. Pass `--kubeconfig PATH` to check
admission. Add `--apply` only for an intended fault on the named test Pod.

```bash
python examples/pod_kill_example.py --namespace chaos-lab --pod web-0
python examples/network_delay_example.py
python examples/http_abort_example.py
python examples/container_faults.py
python -m pytest examples/pytest_integration.py -q
python scripts/publish.py check
```

[Contributing and integration tests](CONTRIBUTING.md) ·
[Changelog](CHANGELOG.md) · [Release process](docs/RELEASING.md) ·
[Apache-2.0 license](LICENSE)
