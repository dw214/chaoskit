"""Opt-in, destructive only to disposable pods in a newly allocated namespace."""

import json
import os
import subprocess
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from kubernetes import client, config

from chaos_sdk import (
    ChaosController,
    ChaosMeshConnectionError,
    ChaosSelector,
    ExperimentAlreadyExistsError,
    ExperimentReplacedError,
    ExperimentTimeoutError,
    HTTPChaos,
    HTTPChaosTarget,
    HTTPReplaceActions,
    NetworkChaos,
    PodChaos,
)
from chaos_sdk.utils import cleanup_orphaned_experiments
from tests.integration.helpers import (
    KUBECONFIG,
    TIMEOUT,
    assert_deleted,
    eventually,
    kubectl,
    require_exclusive_cluster,
    selector,
)

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def lab(isolated_cluster):
    namespace, sdk, core = isolated_cluster
    for name in ("probe", "server", "control", "victim"):
        core.create_namespaced_pod(
            namespace,
            {
                "metadata": {"name": name},
                "spec": {
                    "automountServiceAccountToken": False,
                    "terminationGracePeriodSeconds": 1,
                    "containers": [{"name": "nginx", "image": "nginx:1.30-alpine"}],
                },
            },
            _request_timeout=TIMEOUT,
        )
    kubectl(
        namespace,
        "wait",
        "--for=condition=Ready",
        "pods",
        "--all",
        "--timeout=120s",
        timeout=130,
    )
    return namespace, sdk


def http(namespace, pod):
    """Observe the data path from a separate Pod, independent of CR status."""
    address = kubectl(namespace, "get", "pod", pod, "-o", "jsonpath={.status.podIP}")
    assert address
    result = kubectl(
        namespace,
        "exec",
        "probe",
        "--",
        "sh",
        "-c",
        r"""curl -s --max-time 3 -w '\n%{http_code}' "$1" || case $? in 7|28|52|56) ;; *) exit 1;; esac""",
        "probe",
        f"http://{address}/",
        strip=False,
    )
    body, _, status = result.rpartition("\n")
    return status, body


def test_server_admission_without_creating_experiments(lab, experiment_examples):
    namespace, sdk = lab
    with ChaosController(sdk) as controller:
        for experiment in experiment_examples(namespace):
            experiment.namespace = namespace
            admitted = controller.manager.dry_run(experiment)
            assert admitted["kind"] == experiment.kind
            assert admitted["metadata"]["name"] == experiment.name
            _assert_preserved(experiment.to_crd()["spec"], admitted["spec"])
            assert_deleted(sdk, experiment)
        assert not controller.active_experiments


def _assert_preserved(expected, actual):
    """Allow server defaults while detecting silently dropped or changed fields."""
    if isinstance(expected, dict):
        for key, value in expected.items():
            assert key in actual
            _assert_preserved(value, actual[key])
    else:
        assert json.dumps(expected, sort_keys=True) == json.dumps(actual, sort_keys=True)


@pytest.mark.parametrize("fault", ["partition", "loss", "replace"])
def test_network_and_http_data_path(lab, fault):
    namespace, sdk = lab
    server = selector(namespace, "server")
    probe = selector(namespace, "probe")
    options = {"duration": "60s", "namespace": namespace}
    if fault == "partition":
        experiment = NetworkChaos.create_partition(probe, target=server, **options)
    elif fault == "loss":
        ip = kubectl(namespace, "get", "pod", "server", "-o", "jsonpath={.status.podIP}")
        experiment = NetworkChaos.create_loss(probe, "100", external_targets=[ip], **options)
    else:
        experiment = HTTPChaos.create_replace(
            server,
            80,
            HTTPReplaceActions(code=503, body="chaoskit unavailable"),
            target=HTTPChaosTarget.RESPONSE,
            **options,
        )

    def effect_observed():
        status, body = http(namespace, "server")
        if fault == "replace":
            return (status, body) == ("503", "chaoskit unavailable")
        return status == "000"

    eventually(lambda: http(namespace, "server")[0], "200")
    with ChaosController(sdk) as controller:
        controller.inject(experiment, verify_effect=effect_observed)
        assert http(namespace, "control")[0] == "200"
    assert_deleted(sdk, experiment)
    eventually(lambda: http(namespace, "server")[0], "200")


def test_two_phase_pod_failure_and_recovery(lab):
    namespace, sdk = lab
    experiment = PodChaos.pod_failure(
        selector(namespace, "server"), namespace=namespace, duration="60s"
    )
    with ChaosController(sdk) as controller:
        controller.inject(experiment, wait=False)
        assert controller.manager.wait_for_injection(experiment)
        image = kubectl(
            namespace, "get", "pod", "server", "-o", "jsonpath={.spec.containers[0].image}"
        )
        assert "pause" in image
        eventually(lambda: http(namespace, "server")[0], "000")
        assert http(namespace, "control")[0] == "200"
        controller.remove(experiment)
    assert_deleted(sdk, experiment)
    eventually(lambda: http(namespace, "server")[0], "200")


def test_one_shot_kill(lab):
    namespace, sdk = lab
    experiment = PodChaos.pod_kill(
        selector(namespace, "victim"), namespace=namespace, grace_period=0
    )
    with ChaosController(kubeconfig_path=KUBECONFIG) as controller:
        controller.inject(experiment, timeout=45)
        eventually(
            lambda: kubectl(namespace, "get", "pod", "victim", "--ignore-not-found", "-o", "name"),
            "",
        )
    assert_deleted(sdk, experiment)


def test_container_kill_restarts_only_the_selected_container(lab):
    namespace, sdk = lab
    experiment = PodChaos.container_kill(
        selector(namespace, "control"), ["nginx"], namespace=namespace
    )

    def identity():
        return kubectl(
            namespace,
            "get",
            "pod",
            "control",
            "-o",
            "jsonpath={.metadata.uid}{' '}{.status.containerStatuses[0].restartCount}",
        )

    uid, restarts = identity().split()
    with ChaosController(sdk) as controller:
        controller.inject(experiment)
        eventually(identity, f"{uid} {int(restarts) + 1}")
        assert http(namespace, "server")[0] == "200"
    assert_deleted(sdk, experiment)
    eventually(lambda: http(namespace, "control")[0], "200")


def test_collisions_and_uid_guards(lab):
    namespace, sdk = lab
    experiment = NetworkChaos.create_delay(
        selector(namespace, "probe"), latency="15ms", duration="60s", namespace=namespace
    )
    with ChaosController(sdk) as owner:
        owner.inject(experiment)
        with ChaosController(sdk) as other:
            with pytest.raises(ExperimentAlreadyExistsError):
                other.inject(experiment)
            other.remove(experiment)
        with pytest.raises(ExperimentReplacedError):
            sdk.delete_chaos_resource(experiment.kind, namespace, experiment.name, uid=str(uuid4()))
        current = sdk.get_chaos_resource(experiment.kind, namespace, experiment.name)
        with pytest.raises(ChaosMeshConnectionError):
            sdk.delete_chaos_resource(
                experiment.kind,
                namespace,
                experiment.name,
                uid=current["metadata"]["uid"],
                resource_version="1",
            )
        assert owner.manager.get_status(experiment)["conditions"]
    assert_deleted(sdk, experiment)


def test_unmatched_selector_times_out_and_rolls_back(lab):
    namespace, sdk = lab
    experiment = PodChaos.pod_failure(
        ChaosSelector.from_labels({"absent": "pod"}, [namespace]),
        namespace=namespace,
        duration="30s",
    )
    with ChaosController(sdk) as controller:
        started = time.monotonic()
        with pytest.raises(ExperimentTimeoutError):
            controller.inject(experiment, timeout=2)
        assert time.monotonic() - started < 15
        assert not controller.active_experiments
        assert_deleted(sdk, experiment)


def test_recovered_cleanup_preserves_live_experiment(lab):
    namespace, sdk = lab
    active = NetworkChaos.create_delay(
        selector(namespace, "probe"), latency="5ms", duration="60s", namespace=namespace
    )
    expiring = NetworkChaos.create_delay(
        selector(namespace, "control"), latency="5ms", duration="6s", namespace=namespace
    )
    with ChaosController(sdk) as controller:
        controller.inject(active)
        controller.inject(expiring)
        eventually(lambda: cleanup_orphaned_experiments(sdk, namespace), 1, timeout=25)
        assert cleanup_orphaned_experiments(sdk, namespace, dry_run=False) == 1
        controller.manager.wait_for_deletion(expiring)
        assert controller.manager.get_status(active)["experiment"]["desiredPhase"] == "Run"
    assert_deleted(sdk, active)
    assert_deleted(sdk, expiring)


def test_interrupted_after_server_commit(lab, monkeypatch):
    """The server stores a real object. Interrupt delivery of the create response to the SDK."""
    namespace, sdk = lab
    experiment = NetworkChaos.create_delay(
        selector(namespace, "probe"), namespace=namespace, latency="40ms", duration="20s"
    )
    create = sdk.custom_api.create_namespaced_custom_object
    committed = []

    def interrupt(**params):
        committed.append(create(**params)["metadata"]["uid"])
        raise KeyboardInterrupt("interrupted after commit")

    monkeypatch.setattr(sdk.custom_api, "create_namespaced_custom_object", interrupt)
    with pytest.raises(KeyboardInterrupt, match="after commit"):
        with ChaosController(sdk) as controller:
            controller.inject(experiment)
    assert len(committed) == 1
    assert not controller.active_experiments
    assert_deleted(sdk, experiment)
    eventually(lambda: http(namespace, "server")[0], "200")


def test_abrupt_runner_exit_uses_mesh_deadline_and_external_cleanup(lab):
    """Only the child exits abruptly. The observer outlives the injected fault."""
    namespace, sdk = lab
    assert http(namespace, "server")[0] == "200"
    child = subprocess.run(
        [sys.executable, "-c", _ABRUPT_RUNNER, namespace, KUBECONFIG],
        text=True,
        capture_output=True,
        timeout=45,
    )
    assert child.returncode == 86, child.stderr
    name, uid = json.loads(child.stdout)
    resource = sdk.get_chaos_resource("NetworkChaos", namespace, name)
    assert resource["metadata"]["uid"] == uid
    assert resource["status"]["experiment"]["desiredPhase"] == "Run"
    assert cleanup_orphaned_experiments(sdk, namespace) == 0
    assert http(namespace, "server")[0] == "000"
    assert http(namespace, "control")[0] == "200"
    eventually(lambda: http(namespace, "server")[0], "200", timeout=35)
    eventually(lambda: cleanup_orphaned_experiments(sdk, namespace), 1)
    assert cleanup_orphaned_experiments(sdk, namespace, dry_run=False) == 1
    eventually(lambda: sdk.list_chaos_resources("NetworkChaos", namespace), [])


_ABRUPT_RUNNER = """
import json
import os
import sys
from chaos_sdk import ChaosController, ChaosSelector, NetworkChaos

_, namespace, kubeconfig = sys.argv
experiment = NetworkChaos.create_partition(
    ChaosSelector.from_pods(namespace, ["probe"]),
    ChaosSelector.from_pods(namespace, ["server"]),
    namespace=namespace, duration="14s",
)
with ChaosController(kubeconfig_path=kubeconfig) as controller:
    controller.inject(experiment, timeout=9)
    ref = controller.manager.reference(experiment)
    print(json.dumps([ref.name, ref.uid]), flush=True)
    os._exit(86)  # Deliberately bypass __exit__ and all finally blocks.
"""


def _restart_client(sdk, name):
    """Never restart a component outside the explicitly named, dedicated kind cluster."""
    _, current = config.list_kube_config_contexts(config_file=KUBECONFIG)
    api = sdk.custom_api.api_client
    if current["name"] != f"kind-{name}" or urlsplit(api.configuration.host).hostname not in {
        "127.0.0.1",
        "localhost",
        "::1",
    }:
        pytest.fail("Restart tests require the exact loopback kind context")
    core = client.CoreV1Api(api)
    nodes = core.list_node(_request_timeout=TIMEOUT).items
    if [node.metadata.name for node in nodes] != [f"{name}-control-plane"]:
        pytest.fail("Expected only the named disposable kind control-plane node")
    return core


@pytest.mark.parametrize(
    "component,owner",
    [
        ("controller-manager", "ReplicaSet"),
        ("chaos-daemon", "DaemonSet"),
    ],
)
def test_component_restart_during_partition(lab, component, owner):
    """Admin-only exercise. Ordinary live runs never delete Chaos Mesh component Pods."""
    name = os.environ.get("CHAOS_SDK_RESTART_KIND")
    if not name:
        pytest.skip(
            "Set CHAOS_SDK_RESTART_KIND to the name of an exclusive disposable kind cluster"
        )
    namespace, sdk = lab
    core = _restart_client(sdk, name)
    require_exclusive_cluster(core, namespace)

    def pods():
        return core.list_namespaced_pod(
            "chaos-mesh",
            label_selector=f"app.kubernetes.io/instance=chaos-mesh,app.kubernetes.io/component={component}",
            _request_timeout=TIMEOUT,
        ).items

    (original,) = pods()
    if not any(
        item.controller and item.kind == owner for item in original.metadata.owner_references or ()
    ):
        pytest.fail(f"Missing {owner} for {component}")
    old_uid = original.metadata.uid

    def replacement_ready():
        replacements = [
            p for p in pods() if p.metadata.uid != old_uid and not p.metadata.deletion_timestamp
        ]
        if len(replacements) != 1:
            return False
        replacement = replacements[0]
        if not any(
            c.type == "Ready" and c.status == "True" for c in replacement.status.conditions or ()
        ):
            return False
        if component == "controller-manager":
            holder = kubectl(
                "chaos-mesh", "get", "lease", "chaos-mesh", "-o", "jsonpath={.spec.holderIdentity}"
            )
            return holder.startswith(replacement.metadata.name + "_")
        return True

    experiment = NetworkChaos.create_partition(
        selector(namespace, "probe"),
        selector(namespace, "server"),
        namespace=namespace,
        duration="150s",
    )
    assert http(namespace, "server")[0] == "200"
    with ChaosController(sdk) as controller:
        controller.inject(
            experiment, timeout=20, verify_effect=lambda: http(namespace, "server")[0] == "000"
        )
        ref = controller.manager.reference(experiment)
        require_exclusive_cluster(core, namespace, expected_uid=ref.uid)
        core.delete_namespaced_pod(
            original.metadata.name,
            "chaos-mesh",
            body=client.V1DeleteOptions(preconditions=client.V1Preconditions(uid=old_uid)),
            _request_timeout=TIMEOUT,
        )
        assert http(namespace, "control")[0] == "200"
        eventually(replacement_ready, True, timeout=90)
        assert controller.manager.get_status(ref)["experiment"]["desiredPhase"] == "Run"
        assert http(namespace, "server")[0] == "000"
        assert http(namespace, "control")[0] == "200"
    assert_deleted(sdk, experiment)
    eventually(lambda: http(namespace, "server")[0], "200")
