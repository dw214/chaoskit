"""Protect DNSChaos scope, including mutations after the template was built."""

import pytest
from pydantic import ValidationError

from chaos_sdk.experiments.dns_chaos import DNSChaos, DNSChaosAction
from chaos_sdk.models.selector import ChaosSelector

CLIENT = ChaosSelector.from_pods("lab", ["client"])


def test_specific_dns_queries_and_containers():
    fault = DNSChaos.create_error(
        CLIENT,
        patterns=["backend.lab.svc.cluster.local.", "github.*", "chaos-mes?.org"],
        container_names=["app", "sidecar-2"],
        name="lookup",
        namespace="faults",
        remote_cluster="east",
    )
    assert fault.action is DNSChaosAction.ERROR
    assert fault.to_crd() == {
        "apiVersion": "chaos-mesh.org/v1alpha1",
        "kind": "DNSChaos",
        "metadata": {"name": "lookup", "namespace": "faults"},
        "spec": {
            "mode": "one",
            "selector": {"namespaces": ["lab"], "pods": {"lab": ["client"]}},
            "action": "error",
            "duration": "30s",
            "patterns": ["backend.lab.svc.cluster.local", "github.*", "chaos-mes?.org"],
            "containerNames": ["app", "sidecar-2"],
            "remoteCluster": "east",
        },
    }


def test_all_queries_and_no_specific_container():
    fault = DNSChaos.create_random(CLIENT, duration=None, patterns=None)
    assert fault.action is DNSChaosAction.RANDOM
    assert fault.to_crd()["spec"] == {
        "selector": {"namespaces": ["lab"], "pods": {"lab": ["client"]}},
        "mode": "one",
        "action": "random",
    }
    assert DNSChaos.create_error(CLIENT, ["*"]).to_crd()["spec"]["patterns"] == ["*"]


@pytest.mark.parametrize(
    "patterns",
    [
        [],
        [""],
        [" "],
        ["."],
        ["bad name"],
        ["host\n"],
        ["a..b"],
        ["a.."],
        ["*.com"],
        ["a*b"],
        ["a**"],
        ["github.*."],
        ["https://example.org"],
        ["a" * 64],
        [".".join(["x" * 63] * 4)],
        ["a.com", "a.com."],
        ["a.com", "A.com"],
        [None],
        "example.org",
    ],
)
def test_invalid_dns_patterns(patterns):
    with pytest.raises(ValidationError, match="patterns"):
        DNSChaos.create_error(CLIENT, patterns)


@pytest.mark.parametrize("containers", [[], ["invalid_name"], ["x", "x"], ["a" * 64]])
def test_reject_invalid_container_names(containers):
    with pytest.raises(ValidationError, match="container_names"):
        DNSChaos.create_error(CLIENT, ["kubernetes.*"], container_names=containers)


def test_refuse_invalid_action_and_unknown_fields():
    with pytest.raises(ValidationError, match="action"):
        DNSChaos(selector=CLIENT, action="delay")
    with pytest.raises(ValidationError, match="pattern"):
        DNSChaos.create_error(CLIENT, pattern=["example.org"])


@pytest.mark.parametrize("field", ["patterns", "container_names"])
def test_mutations_cannot_broaden_the_dns_target(field):
    fault = DNSChaos.create_random(CLIENT, ["backend"], container_names=["app"])
    getattr(fault, field).clear()
    with pytest.raises(ValidationError, match=field):
        fault.to_crd()
