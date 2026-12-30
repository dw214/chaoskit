# Migrating a test runner from 0.1.x

Test the wheel in a separate runner before changing the shared dependency.
The methods `inject(model, wait=False)`, `manager.wait_for_injection(model)`,
`remove(model, wait_for_deletion=False)` and `cleanup_all()` remain available.

## Update the adapter

Pass the same authenticated Kubernetes client used for Pod discovery.

```python
from chaos_sdk import ChaosClient, ChaosController

def make_controller(core_api):
    return ChaosController(client=ChaosClient(api_client=core_api.api_client))
```

A caller refreshing credentials can replace `controller.manager.client` with
another `ChaosClient(api_client=refreshed_api)` for the **same cluster and API group**.
Keep the outgoing credentials usable until in-flight calls finish. Use separate
controllers for different clusters. The adapter remains responsible for closing
injected clients.

## Review behavior changes

| Prior usage | Upgrade action |
| --- | --- |
| Subclassing a network experiment and renaming its class | Built-in subclasses now inherit the wire kind. For external-only partitions, use `create_partition(selector, external_targets=[...])` directly. |
| Flattened `spec.target` | Expect `{"mode": "all", "selector": {...}}`. Set `target_mode` and `target_value` to narrow peers. |
| Passing numeric strings to bandwidth fields | Integer strings remain valid inputs. The manifest contains integers. |
| Standalone network `reorder` | Supply a delay with latency. Reordering is emitted as `delay.reorder`. Use `create_netem` to combine delay, loss, duplication, corruption or rate. |
| HTTP bodies encoded manually | Pass the original string or bytes. The SDK applies UTF-8 to strings and base64-encodes the byte field once. |
| HTTP headers and TLS | The CRD filters use `request_headers` and `response_headers`. The TLS secret namespace defaults to the experiment namespace. |
| Inline `PodChaos.scheduler` or a grace period on a container kill | Use a separate [Schedule](https://chaos-mesh.org/docs/define-scheduling-rules/) and reserve `grace_period` for Pod kills. |
| Silently ignored keywords or empty filters | Remove unused parameters. Unknown fields, conflicting scopes, emptied filters and invalid mode values now fail locally. Construct a namespace-only selector explicitly when intentional. |
| Changing defaults after creating a client | Supply `ChaosSettings` to a new client. Unknown configuration keys and invalid updates raise `ValueError`. |
| Calling `manager.apply()` for its side effect | It now returns an immutable `ExperimentRef`. Retain it if reusing the same model. Use it to wait or delete that exact UID. |
| Mutating `active_experiments` or passing an equal copy to `remove` | The list is a snapshot. Keep the submitted object and pass it to `remove`. |
| Ignoring partial cleanup | Catch `CleanupError`, examine `failures`, and retry `controller.close()`. An exception already propagating from the test remains the primary error. |
| Sweeping a namespace with `cleanup_orphaned_experiments` | Preview is now the default. Only labeled, stopped and fully recovered SDK resources qualify. Inspect old, unlabeled resources separately. |
| Versions duplicated in package metadata | The version lives in `chaos_sdk/__init__.py`. Flit reads it during the build. The no-argument publish script only checks and builds. |

## Verify before rollout

Version 0.2.0.dev2 adds six [container fault families](CONTAINER_FAULTS.zh-CN.md).
Existing runners can retain their current RBAC and cleanup scope. Grant access
only to the new kinds they use. The optional `kinds` filter on
`cleanup_orphaned_experiments` also limits which resources are listed.
Memory growth time adds a preflight request even on `apply` and `wait=False`.
Missing stress worker IDs now fail the injection wait. A split wait remains
the caller's responsibility to clean up.

1. Run the [offline and live suites](../CONTRIBUTING.md) with the runner's Kubernetes and Pydantic versions.
2. Check a named Pod fault, a peer partition, an external-only failure and one replacement HTTP body. Confirm the control Pod is unaffected.
3. Interrupt a wait, refresh the client, and check that the original UID disappears. Verify repeated cleanup leaves an unrelated replacement untouched.
4. Roll out to one isolated test job. Keep the prior wheel for rollback. Reconcile any existing experiments before moving jobs to a different version.
