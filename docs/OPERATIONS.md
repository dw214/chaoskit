# Operating Chaos SDK in test runners

## Choose the failure boundary

Use a dedicated test cluster or namespace. Check the experiment namespace,
selected Pod names and network peers before submission. Inspect the
[Chaos Mesh namespace filter](https://chaos-mesh.org/docs/configure-enabled-namespace/)
and the controller's allowed targets. Permission to create a namespaced chaos
resource can affect workloads beyond that namespace if the controller permits it.

Set a duration on ongoing experiments. Chaos Mesh counts
[duration from creation](https://chaos-mesh.org/docs/run-a-chaos-experiment/).
Allow time for selection, injection and measurement. Use a separate control
Pod and measure the recovery path, including a successful request after
deletion. A resource disappearing cannot by itself prove workload recovery.

## Permissions

This namespace-scoped [Kubernetes Role](https://kubernetes.io/docs/reference/access-authn-authz/rbac/)
illustrates the resource operations used by the SDK. Bind it to a dedicated
runner identity. Remove unused kinds. Only enumeration and orphan inspection
need `list`. Server dry-run requires `create`.

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: chaos-sdk-runner
  namespace: chaos-lab
rules:
  - apiGroups: ["chaos-mesh.org"]
    resources:
      - podchaos
      - networkchaos
      - httpchaos
      - iochaos
      - stresschaos
      - dnschaos
      - timechaos
      - jvmchaos
      - blockchaos
    verbs: ["create", "get", "delete", "list"]
```

The live integration suite creates its own namespace, test Pods and Services and uses
`pods/exec`. Run it with separate disposable-cluster credentials. Avoid granting
those extra permissions to a runner that only manages existing experiments.

## Timeouts and retries

| Setting | Default | Scope |
| --- | --- | --- |
| `request_timeout` | 10 s | Connect and read timeouts per HTTP attempt |
| `retry_max_attempts` | 3 | Includes the first request |
| `retry_backoff_multiplier` | 1 s | Initial exponential delay |
| `retry_min_wait`, `retry_max_wait` | 1 s, 10 s | Bounds on the delay, including numeric Retry-After hints |
| `poll_interval`, `wait_timeout` | 2 s, 60 s | Injection polling |
| `wait_for_deletion` arguments | 1 s, 30 s | Poll interval and timeout per removal |

The wait budget starts after submission. Polls use a monotonic deadline and
cap the next sleep and HTTP timeouts to the remaining budget. Creation, lost
response reconciliation and rollback have separate calls. Allow time for all
three in a job timeout. A blocking credential plugin, DNS lookup or the
caller's own transport retries can extend wall-clock time. The SDK cannot
interrupt an already running synchronous call. SDK-created transports disable
nested retries. Review any injected transport's retry policy.

The SDK retries transient transport failures and HTTP 408, 429, 500, 502, 503
and 504. Permission, validation and ordinary name conflicts need intervention.
For a named create, the SDK attaches a unique `chaos-sdk.io/request-id`
annotation. After a lost response it checks the stored annotation and UID.
A matching name alone does not establish ownership.

## Recover from a failed run

| Signal | Runner action |
| --- | --- |
| `ExperimentAlreadyExistsError` | Inspect the existing object. Keep it untouched. Prefer generated names. |
| `ExperimentCreateUncertainError` | Keep the controller and the error's `request_id`. Restore access to the same cluster, then retry `controller.close()`. Inspect the resource again if the API write might still be in flight. |
| `ChaosMeshConnectionError` | Inspect the chained error. Check cluster, credentials, RBAC and webhook availability. Avoid publishing raw API headers or response bodies. |
| `ExperimentFailedError` | The experiment stopped or reported failure. Inspect conditions and container events. This remains catchable as `ExperimentTimeoutError`. |
| `ValidationError` from the SDK during admission | Check that the server preserved required fields. A missing `stressors.memory.time` would turn gradual growth into immediate allocation. |
| `ExperimentTimeoutError` | Check target selection, the last reported event, daemon readiness and the duration budget. A failed synchronous injection attempts rollback. A split wait leaves cleanup to its caller. |
| `ExperimentReplacedError` | A different object occupies the name. Inspect its owner. The controller leaves the replacement untouched. |
| `CleanupError` | Inspect `error.failures` and the controller's `active_experiments`. Retry `close()` after fixing connectivity. A context already unwinding a test failure logs cleanup errors and preserves that original exception. |

When a named POST is interrupted by `KeyboardInterrupt` or `SystemExit`, the SDK
re-raises the original exception with the uncertain creation as its cause.
Use a controller context so the runner can inspect the original request ID and
attempt UID-guarded cleanup on exit. If the API is down, retain the controller
and retry `close()` after reconnecting. A hard process exit bypasses this path.
For that case, keep a separate observer, record the target and resource
identities outside the process and set a finite duration on ongoing faults.

For manual management, keep the immutable reference returned by
`manager.apply(experiment)`. Use `manager.delete(ref)` followed by
`manager.wait_for_deletion(ref)`. A model never submitted through the manager
addresses the current resource by name. The client resolves its UID before
deleting. A name-only request therefore needs read permission and must be
an intentional choice. Kubernetes [deletion preconditions](https://kubernetes.io/docs/reference/kubernetes-api/definitions/delete-options-v1-meta/)
protect replacements, including when an HTTP library replays DELETE.

## Verify an effect independently

An HTTP replacement can report `AllInjected=True` even when the proxy cannot
deliver the response. Use a client on the intended traffic path, establish a
baseline, and require both the expected status and the replacement body. In
this example `controller` owns an isolated scope, and `replacement` is an
HTTPChaos response replacement configured for this test endpoint.

```python
import os
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

def replacement_visible() -> bool:
    try:
        with urlopen(os.environ["LAB_TEST_URL"], timeout=1):
            return False
    except HTTPError as response:
        with response:
            return response.code == 503 and response.read(128) == b"chaoskit unavailable"
    except (URLError, TimeoutError):
        return False

controller.inject(replacement, timeout=20, verify_effect=replacement_visible)
```

The SDK polls the callback only after the controller reports injection.
`False` keeps polling within the original wait deadline. Exceptions propagate.
Use a bounded, synchronous check with no mutations. For split waits, pass
`verify_effect` to `manager.wait_for_injection`. Verify application recovery
separately after deletion.

On a local kind cluster, an HTTP timeout during injection can be a proxy routing
problem. Compare the affected Pod with an unaffected peer and check the daemon
logs. In the proxy's own network namespace, check policy routing and
[`src_valid_mark`](https://docs.kernel.org/networking/ip-sysctl.html).
The Linux kernel documents `0` for asymmetric transparent proxy routing.
In a kindnet test with this value inherited as `1`, both 2.8.7 and 2.8.10
reported successful injection while HTTP timed out. Testing `0` only inside
that disposable proxy namespace restored the expected 503. The SDK never
changes host networking or kernel parameters.

## Inspect recovered resources

For a runner crash, inspect only the dedicated namespace first.

```bash
kubectl --kubeconfig "$LAB_KUBECONFIG" -n chaos-lab get podchaos,networkchaos,httpchaos \
  -l app.kubernetes.io/managed-by=chaos-sdk
```

The helper previews completed resources by default. A candidate must be
SDK-labeled, in the requested namespace, stopped, fully recovered, and not
already deleting. The helper cannot establish whether a still-running fault
has been abandoned. Review those resources and older unlabeled objects separately.

```python
import os
from chaos_sdk import ChaosClient
from chaos_sdk.utils import cleanup_orphaned_experiments

client = ChaosClient(kubeconfig_path=os.environ["LAB_KUBECONFIG"])
try:
    count = cleanup_orphaned_experiments(client, namespace="chaos-lab")
    print(f"{count} recovered experiments eligible for cleanup")
finally:
    client.close()
```

The default sweep covers PodChaos, NetworkChaos and HTTPChaos. For newer kinds
pass `kinds=("IOChaos", "DNSChaos")` or import `SUPPORTED_KINDS` from `chaos_sdk`
and pass `kinds=SUPPORTED_KINDS`. Every selected kind requires list permission.
Scoped controller cleanup always covers the experiments submitted through it.

After review, pass `dry_run=False` to request deletion. The helper lists again
and uses UID and resource version preconditions on each candidate. An optional
`label_selector` narrows the list. A successful count means requests were
accepted. Check finalization separately. Failures are aggregated in
`CleanupError.failures`. Investigate stuck finalizers with the controller and
daemon logs before taking corrective action.
