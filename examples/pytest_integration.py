"""Run offline by default. Opt in to an experiment on a dedicated test Pod."""

import os

import pytest

from chaos_sdk import ChaosController, ChaosResourceNotFoundError, ChaosSelector, NetworkChaos


@pytest.fixture
def delay():
    namespace = os.environ.get("CHAOS_DEMO_NAMESPACE", "chaos-lab")
    pod = os.environ.get("CHAOS_DEMO_POD", "web-0")
    return NetworkChaos.create_delay(
        selector=ChaosSelector.from_pods(namespace, [pod]),
        namespace=namespace,
        latency="200ms",
        jitter="0ms",
        duration="30s",
    )


def test_delay_manifest(delay):
    spec = delay.to_crd()["spec"]
    assert spec["delay"]["latency"] == "200ms"
    assert spec["duration"] == "30s"


@pytest.fixture
def controller():
    kubeconfig = os.environ.get("CHAOS_DEMO_KUBECONFIG")
    if not kubeconfig:
        pytest.skip("Set CHAOS_DEMO_KUBECONFIG only for an isolated test cluster")
    with ChaosController(kubeconfig_path=kubeconfig) as scope:
        yield scope


def test_delay_lifecycle(controller, delay):
    # If an assertion fails, exiting the fixture still attempts cleanup.
    controller.manager.dry_run(delay)
    controller.inject(delay, timeout=20)
    status = controller.manager.get_status(delay)
    assert any(
        item["type"] == "AllInjected" and item["status"] == "True" for item in status["conditions"]
    )
    # Measure application latency here, before removing the experiment.
    controller.remove(delay)
    with pytest.raises(ChaosResourceNotFoundError):
        controller.manager.get_status(delay)
