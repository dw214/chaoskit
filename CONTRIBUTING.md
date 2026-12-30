# Contributing

## Local checks

Use Python 3.12 for the development tools. The library also supports older
interpreters. Use Python 3.8-compatible syntax and public APIs in the SDK.

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest -m 'not live' --cov=chaos_sdk --cov-report=term-missing
python scripts/publish.py check
```

The check command runs Ruff, Black, mypy, offline pytest, distribution builds,
Twine checks and an isolated wheel import. No credentials or cluster are needed.
The HTTP transport tests bind an ephemeral port on the local loopback interface.

## Verify CRDs offline

Set `CHAOS_MESH_CHART` to a trusted local Chaos Mesh Helm archive. The tests
read the served schemas directly from the archive. They check for unknown
fields, missing field examples and drift in the [fault catalog](docs/faults-2.8.csv).
They do not install a chart. The expected wire values in
[`tests/fault_matrix.py`](tests/fault_matrix.py) are maintained independently
of the SDK serializers. Each case is crossed with every source selection mode.

```bash
CHAOS_MESH_CHART="$HOME/.cache/helm/repository/chaos-mesh-2.8.7.tgz" \
  python -m pytest tests/test_crd_schema.py -q
```

## Run the live suite

Use an isolated, disposable cluster with Chaos Mesh installed, functioning
network emulation, HTTPChaos, Chaos DNS Server, FUSE, cgroup v2 and JVM attach
support. The runner needs `kubectl` and permission to create and delete namespaces,
manage test Pods and Services, exec into a Pod, and manage the nine experiment
kinds. Keep ordinary unit-test jobs free of live credentials. Set
`CHAOS_MESH_CHART` to the installed release for version-specific admission examples.

```bash
CHAOS_SDK_LIVE_KUBECONFIG=/path/to/disposable.kubeconfig \
  python -m pytest tests/integration -m live -x -v --durations=10
```

Each module creates a random `chaos-sdk-*` namespace annotated for Chaos Mesh.
The basic suite uses four nginx Pods. The effect suite uses seven ephemeral
Python Pods with HTTP and IPv4 UDP listeners. It checks timing, packet delivery,
integrity, order, direction and the unaffected control. Ensure the cluster can
pull `nginx:1.30-alpine`, `python:3.12-slim-bookworm` and
`eclipse-temurin:11-jdk-jammy`. Run the modules serially on a quiet cluster
where baseline request time is below 180 ms. The DNS probes expect IPv4
ClusterIP services. The I/O suite writes only a new memory-backed emptyDir.
The [container guide](docs/CONTAINER_FAULTS.zh-CN.md) lists the measured effects.

One test deliberately exits its own child process without running finalizers.
The parent verifies a bounded fault recovers before external cleanup.
Teardown deletes the exact test namespace by UID and waits for removal. Review
the [recovery guide](docs/OPERATIONS.md) if the process is interrupted or
HTTPChaos reports success while the tested endpoint times out. The tests do
not change host networking. The device tests below require a separate guest.

### Optional JVM SQL tests

Supply absolute paths to unmodified Connector/J JARs. The suite checks each
SHA-256 before copying it to a disposable Pod, and skips versions without a
path. It uses a private `mariadb:11.4` sidecar listening on loopback only.

```bash
CHAOS_SDK_LIVE_KUBECONFIG=/path/to/disposable.kubeconfig \
CHAOS_SDK_CONNECTOR_J_5=/path/to/mysql-connector-java-5.1.49.jar \
CHAOS_SDK_CONNECTOR_J_8=/path/to/mysql-connector-j-8.0.33.jar \
  python -m pytest tests/integration/test_live_jvm_mysql.py -v
```

### Optional block device tests

The ordinary live suite tests rejection and rollback for an unsupported
emptyDir. Positive tests require a **separate, disposable single-node VM** with
two dedicated virtual disks. Keep `CHAOS_SDK_BLOCK_GUEST_UID` unset everywhere
else. Do not point these tests at a development host or shared storage.

1. Use a node named `chaoskit-block` with [chaos-driver](https://chaos-mesh.org/docs/simulate-block-chaos-on-kubernetes/)
   installed **inside the guest**. Both test devices must offer the IOEM scheduler.
   Record the original schedulers. The root disk must be a third device.
2. Attach two separate 128 MiB virtual disks. Mount `vdb` (serial `cktarget`) at
   `/mnt/ck-target` and `vdc` (serial `ckcontrol`) at `/mnt/ck-control`. Each
   directory must contain a readable `probe.bin` of exactly 4096 bytes, all
   ASCII `T` for the target and all ASCII `C` for the control. The test Pod
   mounts these paths read-only and runs as UID 10001 with all capabilities dropped.
3. Check that the guest's chaos-daemon resolves `/mnt/ck-target` to `vdb`.
   On K3s the daemon may need a read-only mount of the dedicated directory at
   the same path. Leave the control disk unmapped in the daemon.
4. Verify the single node UID independently, then supply that exact value.
   Run only the direct read tests in this guest. They inspect node identity,
   other workloads, active experiments, disk serials, sizes and device numbers.

```bash
CHAOS_SDK_LIVE_KUBECONFIG=/path/to/dedicated-guest.kubeconfig \
CHAOS_SDK_BLOCK_GUEST_UID=verified-disposable-node-uid \
  python -m pytest tests/integration/test_live_block.py -k direct_read -v --log-cli-level=INFO
```

Verify that the original experiment UIDs are gone and both SHA-256 values are
unchanged. Removing a rule can leave the target scheduler set to `ioem-mq`.
Restore its recorded value inside the guest once all activity has stopped,
then destroy the guest and its disposable disks.

### Optional Chaos Mesh component restarts

These two cases **delete real Chaos Mesh component Pods** by UID and wait
for replacements. Leave `CHAOS_SDK_RESTART_KIND` unset for ordinary runs.
Only enable it on your own disposable, single-node kind cluster with a loopback
API endpoint, a single controller with leader election and a DaemonSet. The
Helm release and namespace must both be named `chaos-mesh`. The runner also
needs to list nodes, Pods, all experiment kinds, schedules and workflows across
the cluster, delete the
component Pods, and read the leader Lease. No other workloads or experiments
should be using this cluster.

```bash
CHAOS_SDK_LIVE_KUBECONFIG=/path/to/disposable.kubeconfig \
CHAOS_SDK_RESTART_KIND=your-disposable-kind-name \
  python -m pytest tests/integration/test_live_chaos.py -k component_restart -x -v
```

## Design and review

- `models/` validates shared scope and metadata. `BaseChaos.to_crd` renders a
  validated snapshot and delegates action-specific fields to the experiment.
- `experiments/` contains the typed factories and parameter models. Preserve
  the public import paths and register new kinds in the typed model registry.
  Add wire expectations to `tests/fault_matrix.py` and field coverage to
  `tests/conftest.py`. Put version-sensitive admission checks and per-kind
  injection evidence on the model so the manager can retain its common lifecycle.
- `ChaosClient` owns Kubernetes API details, transport retries and error
  translation. Inject an existing `ApiClient` when integrating with a runner.
- `ChaosManager` tracks submitted identities and observes the lifecycle.
  `ChaosController` owns rollback and deterministic cleanup for one scope.
  Keep cleanup paths safe to retry after partial failure.

For a defect, add a reproducing test before changing behavior. Exercise
validation and serialization, then the external boundary. Include a case for
failed or delayed responses when modifying writes. Keep schema changes and
[upgrade instructions](docs/MIGRATION.md) together. Run both the oldest supported
dependency combination and the runner's actual combination before a release.
