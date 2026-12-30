"""Bounded, cluster-specific test observations and cleanup checks."""

import json
import os
import subprocess
import time

import pytest

from chaos_sdk import ChaosResourceNotFoundError, ChaosSelector
from chaos_sdk.models.enums import CHAOS_KINDS

KUBECONFIG = os.environ.get("CHAOS_SDK_LIVE_KUBECONFIG")
TIMEOUT = (5, 10)


def eventually(probe, expected, timeout=45):
    deadline = time.monotonic() + timeout
    while True:
        observed = probe()
        if observed == expected:
            return
        if time.monotonic() >= deadline:
            pytest.fail(f"Expected {expected!r}, last observed {observed!r}")
        time.sleep(0.5)


def kubectl(namespace, *args, timeout=30, strip=True):
    command = ["kubectl", "--kubeconfig", KUBECONFIG, "--namespace", namespace, *args]
    output = subprocess.run(
        command, check=True, stdout=subprocess.PIPE, text=True, timeout=timeout
    ).stdout
    return output.strip() if strip else output


def require_exclusive_cluster(core, namespace, expected_uid=None):
    """Fail closed if a shared workload or any unexpected experiment is present."""
    allowed = {namespace, "kube-system", "local-path-storage", "chaos-mesh"}
    pods = core.list_pod_for_all_namespaces(_request_timeout=TIMEOUT).items
    if any(pod.metadata.namespace not in allowed for pod in pods):
        pytest.fail("Refusing to restart a component alongside unrelated workloads")
    resources = [kind.lower() for kind in CHAOS_KINDS] + ["schedules", "workflows"]
    kinds = ",".join(f"{name}.chaos-mesh.org" for name in resources)
    items = json.loads(kubectl(namespace, "get", kinds, "-A", "-o", "json"))["items"]
    expected = [expected_uid] if expected_uid else []
    if [item["metadata"]["uid"] for item in items] != expected:
        pytest.fail("Refusing to restart a component alongside unrelated experiments")


def selector(namespace, name):
    return ChaosSelector.from_pods(namespace, [name])


def assert_deleted(sdk, experiment):
    with pytest.raises(ChaosResourceNotFoundError):
        sdk.get_chaos_resource(experiment.kind, experiment.namespace, experiment.name)
