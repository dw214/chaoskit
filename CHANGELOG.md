# Changelog

## Unreleased · 0.2.0.dev2

### Container and storage experiments

- Added typed IOChaos, StressChaos, DNSChaos, TimeChaos, JVMChaos and BlockChaos
  models, action factories and shared container selection. See the
  [fault guide](docs/CONTAINER_FAULTS.zh-CN.md) for execution boundaries.
- Prevented silent pruning of memory growth time and detected stress injections
  with missing worker IDs. Failed synchronous waits use the same rollback path.
- Added `SUPPORTED_KINDS` and an explicit `kinds` filter to recovered-resource
  cleanup. Existing calls retain their previous permissions and scope.
- Expanded the action and selection matrix to 200 cases and added independent
  DNS, I/O, resource, clock, JVM and dedicated-device observations.

## Earlier development build · 0.2.0.dev1

### Fault coverage and interrupted creates

- Preserve the original interruption and the request ID when a named POST is
  interrupted by `KeyboardInterrupt` or `SystemExit`. Context exit checks the
  submitted identity before attempting cleanup.
- Added the [2.8 fault inventory](docs/FAULTS.zh-CN.md), schema drift checks,
  100 action and mode combinations, and live tests for packet delivery,
  HTTP direction, selection scope, overlapping faults and runner exits.
- Added separately enabled component restart tests for disposable single-node
  kind clusters. The normal live suite does not restart Chaos Mesh components.

## Earlier development build · 0.2.0.dev0

### Reliability and cleanup

- Explicit kubeconfigs take precedence. Runners can pass an authenticated
  Kubernetes client and independent, immutable settings.
- Added bounded HTTP requests, monotonic waits, transient error classification,
  create reconciliation and UID-guarded deletion. Status errors include
  the last available failure detail.
- Controllers roll back failed synchronous injections and retain failed
  cleanup entries. Completed-resource inspection now defaults to a preview
  and requires managed, stopped and recovered experiments.
- Added server-side admission checks with `ChaosManager.dry_run()`.
- Added the optional `verify_effect` callback to check the application path
  within the injection wait deadline.

### Models

- Fixed nested peer selectors, numeric bandwidth fields, packet reordering,
  HTTP header filters and text/bytes encoding.
- Added external-only partition targets, combined netem rules and independent
  peer selection modes. Exported `NetworkDirection` at package level.
- Validated names, selector scope, compound durations and action parameters.
  Unsupported fields now fail locally. See [migration notes](docs/MIGRATION.md).

### Development

- Added offline, local HTTP, Helm CRD and opt-in live tests.
- Examples default to local rendering. Release tooling defaults to local checks
  and builds from one version source. Removed the Tenacity runtime dependency.

### Earlier unreleased changes

- Added HTTPChaos actions, TLS options and an HTTP abort example.
- Aligned package naming with `chaos-sdk`, enabled namespace-only selectors,
  and included `py.typed` in distributions.
