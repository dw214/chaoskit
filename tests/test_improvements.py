"""Public API and complete wire formats for common workflows."""

import pytest
from pydantic import ValidationError

import chaos_sdk
from chaos_sdk import (
    ChaosMode,
    ChaosSelector,
    NetworkChaos,
    NetworkDirection,
    PodChaos,
)


def test_all_documented_exports_are_importable():
    assert len(chaos_sdk.__all__) == len(set(chaos_sdk.__all__))
    for symbol in chaos_sdk.__all__:
        assert getattr(chaos_sdk, symbol) is not None


def test_auto_name_generation():
    selector = ChaosSelector.from_labels({"app": "test"})
    assert PodChaos.pod_kill(selector).name.startswith("podchaos-")
    assert NetworkChaos.create_delay(selector).name.startswith("networkchaos-")
    assert PodChaos.pod_failure(selector, name="my-custom-chaos").name == "my-custom-chaos"


def test_selector_advanced_fields():
    expression = {"key": "tier", "operator": "In", "values": ["frontend", "backend"]}
    selector = ChaosSelector(
        label_selectors={"app": "web"},
        node_selectors={"zone": "us-west-1a"},
        pod_phase_selectors=["Running", "Pending"],
        expression_selectors=[expression],
    )
    assert selector.to_crd_dict() == {
        "labelSelectors": {"app": "web"},
        "nodeSelectors": {"zone": "us-west-1a"},
        "podPhaseSelectors": ["Running", "Pending"],
        "expressionSelectors": [expression],
    }


def test_podchaos_grace_period_and_remote_cluster():
    selector = ChaosSelector.from_labels({"app": "database"})
    chaos = PodChaos.pod_kill(selector, grace_period=10, remote_cluster="cluster-west")
    spec = chaos.to_crd()["spec"]
    assert spec["gracePeriod"] == 10
    assert spec["remoteCluster"] == "cluster-west"
    with pytest.raises(ValidationError, match="grace_period"):
        PodChaos.container_kill(selector, ["sidecar"], grace_period=10)
    with pytest.raises(ValidationError, match="Schedule"):
        PodChaos.pod_kill(selector, scheduler={"cron": "@every 5m"})


def test_networkchaos_advanced_fields():
    selector = ChaosSelector.from_labels({"app": "api"})
    delay = NetworkChaos.create_delay(
        selector,
        latency="200ms",
        jitter="50ms",
        direction=NetworkDirection.TO,
        device="eth1",
        external_targets=["192.0.2.1", "example.com"],
    )
    spec = delay.to_crd()["spec"]
    assert spec["direction"] == "to"
    assert spec["device"] == "eth1"
    assert spec["externalTargets"] == ["192.0.2.1", "example.com"]
    partition = NetworkChaos.create_partition(
        selector, ChaosSelector.from_labels({"app": "database"}), NetworkDirection.BOTH
    )
    spec = partition.to_crd()["spec"]
    assert spec["direction"] == "both"
    assert spec["target"] == {"mode": "all", "selector": {"labelSelectors": {"app": "database"}}}


def test_complete_crd_structure():
    selector = ChaosSelector(
        namespaces=["lab"],
        label_selectors={"app": "web", "tier": "frontend"},
        node_selectors={"zone": "us-east-1a"},
        pod_phase_selectors=["Running"],
    )
    chaos = PodChaos.container_kill(
        selector, ["nginx", "sidecar"], namespace="lab", mode=ChaosMode.FIXED, value="2"
    )
    assert chaos.to_crd() == {
        "apiVersion": "chaos-mesh.org/v1alpha1",
        "kind": "PodChaos",
        "metadata": {"name": chaos.name, "namespace": "lab"},
        "spec": {
            "action": "container-kill",
            "containerNames": ["nginx", "sidecar"],
            "mode": "fixed",
            "value": "2",
            "selector": {
                "namespaces": ["lab"],
                "labelSelectors": {"app": "web", "tier": "frontend"},
                "nodeSelectors": {"zone": "us-east-1a"},
                "podPhaseSelectors": ["Running"],
            },
        },
    }
