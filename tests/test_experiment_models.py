"""Wire-format and targeting contracts for Chaos Mesh v1alpha1."""

import base64
import json

import pytest
from pydantic import ValidationError

from chaos_sdk import (
    ChaosMode,
    ChaosSelector,
    HTTPChaos,
    HTTPChaosTarget,
    HTTPChaosTLS,
    HTTPPatchActions,
    HTTPPatchBodyAction,
    HTTPReplaceActions,
    NetworkChaos,
    NetworkDelayParams,
    NetworkPartitionParams,
    NetworkReorderParams,
    PodChaos,
)
from chaos_sdk.models.enums import NetworkDirection


@pytest.fixture
def source():
    return ChaosSelector.from_pods("test-ns", ["worker-0"])


@pytest.fixture
def peers():
    return ChaosSelector.from_pods("test-ns", ["worker-1", "worker-2"])


def test_partition_selects_all_named_peers_independently_of_source_mode(source, peers):
    chaos = NetworkChaos.create_partition(source, peers, NetworkDirection.BOTH, duration="24h")
    spec = chaos.to_crd()["spec"]
    assert spec["action"] == "partition"
    assert spec["direction"] == "both"
    assert spec["mode"] == "one"
    assert spec["target"] == {"mode": "all", "selector": peers.to_crd_dict()}


def test_partition_direct_params_and_custom_target_mode(source, peers):
    chaos = NetworkChaos(
        selector=source,
        action="partition",
        partition=NetworkPartitionParams(direction="from", target=peers),
        target_mode="fixed",
        target_value="1",
        target_device="eth1",
        remote_cluster="west",
    )
    spec = chaos.to_crd()["spec"]
    assert spec["target"] == {"selector": peers.to_crd_dict(), "mode": "fixed", "value": "1"}
    assert spec["targetDevice"] == "eth1"
    assert spec["remoteCluster"] == "west"


def test_partition_external_only_needs_no_dummy_target(source):
    chaos = NetworkChaos.create_partition(source, external_targets=["192.0.2.1"])
    spec = chaos.to_crd()["spec"]
    assert spec["direction"] == "to"
    assert spec["externalTargets"] == ["192.0.2.1"]
    assert "target" not in spec


def test_external_partition_adapter_can_remove_the_target(source):
    class ExternalPartition(NetworkChaos):
        def _build_action_spec(self):
            spec = super()._build_action_spec()
            del spec["target"]
            return spec

    chaos = ExternalPartition.create_partition(source, source, external_targets=["192.0.2.1"])
    chaos.mode = ChaosMode.ALL
    crd = chaos.to_crd()
    assert crd["kind"] == "NetworkChaos"
    assert crd["spec"]["mode"] == "all"
    assert "target" not in crd["spec"]


def test_loss_to_pods_retains_target(source, peers):
    chaos = NetworkChaos.create_loss(
        source, loss="100", direction="both", target=peers, tc_parameter=None
    )
    spec = chaos.to_crd()["spec"]
    assert spec["target"] == {"selector": peers.to_crd_dict(), "mode": "all"}
    assert spec["loss"] == {"loss": "100", "correlation": "0"}
    assert "tcParameter" not in spec


@pytest.mark.parametrize(
    "params",
    [
        {"external_targets": []},
        {"external_targets": [""]},
        {"external_targets": ["host name"]},
        {"external_targets": [42]},
        {"external_targets": ["example.com"], "direction": "from"},
        {"direction": "both"},
        {"target_mode": "one"},
        {"target_value": "2"},
        {"target_device": "eth1"},
    ],
)
def test_reject_ambiguous_network_scope(source, params):
    with pytest.raises(ValidationError):
        NetworkChaos.create_loss(source, **params)


def test_partition_requires_explicit_targets(source, peers):
    with pytest.raises(ValidationError, match="target"):
        NetworkChaos.create_partition(source)
    with pytest.raises(ValidationError, match="value"):
        NetworkChaos.create_partition(source, peers, target_mode="fixed-percent")
    with pytest.raises(ValidationError, match="partition"):
        NetworkChaos.create_partition(source, peers, loss={"loss": "10"})
    with pytest.raises(ValidationError, match="partition"):
        NetworkChaos.create_loss(source, partition={"direction": "to", "target": peers})


def test_scope_and_parameters_are_rechecked_after_in_place_edits(source):
    chaos = NetworkChaos.create_loss(source, external_targets=["192.0.2.1"])
    chaos.external_targets.clear()
    with pytest.raises(ValidationError):
        chaos.to_crd()

    chaos = NetworkChaos.create_delay(source)
    chaos.delay.latency = "tomorrow"
    with pytest.raises(ValidationError):
        chaos.to_crd()


def test_bandwidth_uses_integer_crd_fields_even_for_legacy_strings(source):
    chaos = NetworkChaos.create_bandwidth(
        source, rate="2mbit", limit="1000", buffer=4096, peakrate="12000", minburst="3000"
    )
    assert chaos.to_crd()["spec"]["bandwidth"] == {
        "rate": "2mbit",
        "limit": 1000,
        "buffer": 4096,
        "peakrate": 12000,
        "minburst": 3000,
    }


@pytest.mark.parametrize(
    "params", [{"limit": "0"}, {"buffer": True}, {"rate": "1G"}, {"minburst": -1}]
)
def test_reject_invalid_bandwidth(source, params):
    with pytest.raises(ValidationError):
        NetworkChaos.create_bandwidth(source, **params)


def test_netem_combines_typed_parameters_and_legacy_tc_parameter(source):
    chaos = NetworkChaos.create_netem(
        selector=source,
        delay=NetworkDelayParams(latency="1.5ms", reorder={"reorder": "15", "gap": "2"}),
        loss={"loss": "10"},
        tc_parameter={"rate": {"rate": "10mbps"}},
        corrupt={"corrupt": "0.2"},
        duplicate={"duplicate": "3"},
    )
    spec = chaos.to_crd()["spec"]
    assert spec["action"] == "netem"
    assert spec["delay"]["reorder"] == {"gap": 2, "correlation": "0", "reorder": "15"}
    assert spec["loss"]["loss"] == "10"
    assert spec["duplicate"]["duplicate"] == "3"
    assert spec["corrupt"]["corrupt"] == "0.2"
    assert spec["rate"] == {"rate": "10mbps"}
    assert "tcParameter" not in spec


def test_packet_reordering_is_nested_under_delay(source):
    reorder = NetworkReorderParams(reorder="10", gap="1")
    for chaos in (
        NetworkChaos.create_delay(source, latency="20ms", reorder=reorder),
        NetworkChaos(selector=source, action="reorder", delay={"latency": "20ms"}, reorder=reorder),
    ):
        spec = chaos.to_crd()["spec"]
        assert spec["action"] == "delay"
        assert "reorder" not in spec
        assert spec["delay"]["reorder"]["gap"] == 1


@pytest.mark.parametrize(
    "params",
    [
        {"action": "delay"},
        {"action": "delay", "delay": {"latency": "3000000h"}},
        {"action": "delay", "delay": {"latency": "1s", "jitter": "9223372036854775808ns"}},
        {
            "action": "delay",
            "delay": {"latency": "1ms", "reorder": {"reorder": "10", "gap": 2**63}},
        },
        {"action": "loss", "loss": {"loss": "10"}, "delay": {"latency": "10ms"}},
        {"action": "netem"},
        {"action": "netem", "tc_parameter": {"selector": {}}},
        {"action": "netem", "tc_parameter": {"loss": {"loss": "101"}}},
        {"action": "netem", "tc_parameter": {"loss": {"loss": "1"}}, "loss": {"loss": "2"}},
        {"action": "reorder", "reorder": {"reorder": "50", "gap": "1"}},
        {"action": "loss", "loss": {"loss": "1"}, "reorder": {"reorder": "50", "gap": 1}},
        {"action": "delay", "delay": {"latency": "1ms", "reorder": {"gap": "2"}}},
        {"action": "loss", "loss": {"loss": "1", "correlaton": "20"}},
    ],
)
def test_reject_ignored_or_unsupported_network_parameters(source, params):
    with pytest.raises(ValidationError):
        NetworkChaos(selector=source, **params)


def test_http_header_filters_and_tls_namespace_survive_serialization(source):
    chaos = HTTPChaos.create_abort(
        source,
        443,
        target=HTTPChaosTarget.RESPONSE,
        request_headers={"Host": "api.example.com"},
        response_headers={"Content-Type": "text/plain"},
        code=200,
        namespace="control",
        tls=HTTPChaosTLS(secret_name="proxy-cert"),
    )
    spec = chaos.to_crd()["spec"]
    assert spec["request_headers"] == {"Host": "api.example.com"}
    assert spec["response_headers"] == {"Content-Type": "text/plain"}
    assert "requestHeaders" not in spec and "responseHeaders" not in spec
    assert spec["tls"]["secretNamespace"] == "control"
    assert spec["tls"]["secretName"] == "proxy-cert"
    assert spec["abort"] is True


def test_http_delay_without_ca_override(source):
    chaos = HTTPChaos.create_delay(
        source, 443, delay="500ms", tls=HTTPChaosTLS(secret_name="cert", ca_name=None)
    )
    spec = chaos.to_crd()["spec"]
    assert spec["delay"] == "500ms"
    assert "caName" not in spec["tls"]


@pytest.mark.parametrize("body", ["服务不可用", b"\xff\x00", "YWJj"])
def test_http_replace_encodes_raw_text_and_bytes_once(source, body):
    chaos = HTTPChaos.create_replace(
        source, 8080, HTTPReplaceActions(code=503, body=body), target=HTTPChaosTarget.RESPONSE
    )
    spec = json.loads(json.dumps(chaos.to_crd()))["spec"]
    assert spec["replace"]["code"] == 503
    raw = body.encode("utf-8") if isinstance(body, str) else body
    assert base64.b64decode(spec["replace"]["body"], validate=True) == raw


def test_http_combines_actions_and_preserves_patch_pairs_and_json(source):
    patch = HTTPPatchActions(
        headers=[["X-Test", "a"], ["X-Test", "b"]],
        queries=[["key", "value"]],
        body=HTTPPatchBodyAction(value='{"remove": null}'),
    )
    chaos = HTTPChaos.create_patch(
        source,
        443,
        patch,
        method="GET",
        path="/v1/*",
        delay="1s10ms",
        replace=HTTPReplaceActions(method="POST", path="/v2"),
        tls=HTTPChaosTLS(secret_name="test", secret_namespace="certs"),
        remote_cluster="east",
    )
    spec = chaos.to_crd()["spec"]
    assert spec["patch"] == patch.model_dump()
    assert spec["replace"] == {"method": "POST", "path": "/v2"}
    assert spec["delay"] == "1s10ms"
    assert spec["tls"]["secretNamespace"] == "certs"
    assert spec["remoteCluster"] == "east"


@pytest.mark.parametrize(
    "params",
    [
        {"target": "Request", "replace": {"code": 418}},
        {"target": "Request", "response_headers": {"X": "Y"}, "abort": True},
        {"target": "Request", "code": 503, "abort": True},
        {"target": "Request", "method": "INVALID", "abort": True},
        {"target": "Response", "replace": {"method": "PUT"}},
        {"target": "Response", "replace": {"queries": {"a": "1"}}},
        {"target": "Response", "patch": {"queries": [["a", "1"]]}},
        {"target": "Response", "patch": {"headers": []}},
        {"target": "Response", "patch": {}},
        {"target": "Response", "patch": {"headers": [["only-key"]]}},
        {"target": "Response", "patch": {"body": {"value": "not-json"}}},
        {"target": "Response", "patch": {"body": {"value": "NaN"}}},
        {"target": "Response", "replace": {}},
        {"target": "Request", "abort": False},
        {"target": "Request", "delay": "-1s"},
        {"target": "Request", "delay": "0s"},
        {"target": "Request", "abort": True, "tls": {"secret_name": ""}},
        {
            "target": "Request",
            "abort": True,
            "tls": {"secret_namespace": " ", "secret_name": "cert"},
        },
    ],
)
def test_reject_noop_or_inapplicable_http_actions(source, params):
    with pytest.raises(ValidationError):
        HTTPChaos(selector=source, port=8080, **params)


def test_pod_action_fields(source):
    assert PodChaos.pod_failure(source).to_crd()["spec"]["duration"] == "30s"
    assert PodChaos.pod_kill(source, grace_period=0).to_crd()["spec"]["gracePeriod"] == 0
    spec = PodChaos.container_kill(source, ["sidecar"]).to_crd()["spec"]
    assert spec["containerNames"] == ["sidecar"]
    assert "gracePeriod" not in spec


@pytest.mark.parametrize(
    "params",
    [
        {"action": "container-kill", "container_names": []},
        {"action": "container-kill", "container_names": ["  "]},
        {"action": "container-kill", "container_names": ["web server"]},
        {"action": "container-kill", "container_names": ["sidecar"], "grace_period": 5},
        {"action": "pod-kill", "container_names": ["sidecar"]},
        {"action": "pod-kill", "scheduler": {"cron": "@daily"}},
    ],
)
def test_reject_invalid_pod_action_fields(source, params):
    with pytest.raises(ValidationError):
        PodChaos(selector=source, **params)
