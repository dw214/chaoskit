"""Offline regression tests for the failure signals of the live suite."""

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from chaos_sdk.models.enums import CHAOS_KINDS
from tests.integration import helpers, test_live_jvm
from tests.integration.test_fault_effects import _abort_seen
from tests.integration.test_live_block import _reader_pod, _require_guest, _require_test_disks
from tests.integration.test_live_chaos import http


def test_restart_refuses_foreign_workloads_before_running_kubectl(monkeypatch):
    core = Mock()
    other = SimpleNamespace(metadata=SimpleNamespace(namespace="unrelated"))
    core.list_pod_for_all_namespaces.return_value.items = [other]
    command = Mock()
    monkeypatch.setattr(helpers, "kubectl", command)
    with pytest.raises(pytest.fail.Exception, match="unrelated workloads"):
        helpers.require_exclusive_cluster(core, "lab")
    command.assert_not_called()


def test_restart_requires_exact_uid_and_checks_all_experiment_kinds(monkeypatch):
    core = Mock()
    core.list_pod_for_all_namespaces.return_value.items = []
    own = {"metadata": {"uid": "ours"}}
    foreign = {"kind": "IOChaos", "metadata": {"uid": "foreign"}}
    command = Mock(return_value=json.dumps({"items": [own]}))
    monkeypatch.setattr(helpers, "kubectl", command)
    helpers.require_exclusive_cluster(core, "lab", "ours")
    kinds = command.call_args.args[2].split(",")
    assert set(kinds) == {
        f"{name.lower()}.chaos-mesh.org" for name in [*CHAOS_KINDS, "schedules", "workflows"]
    }
    for items in ([own, foreign], [foreign], []):
        command.return_value = json.dumps({"items": items})
        with pytest.raises(pytest.fail.Exception, match="experiments"):
            helpers.require_exclusive_cluster(core, "lab", "ours")
    command.side_effect = subprocess.CalledProcessError(1, "kubectl")
    with pytest.raises(subprocess.CalledProcessError):
        helpers.require_exclusive_cluster(core, "lab")


def test_prior_success_does_not_turn_a_request_abort_into_a_response_abort():
    before = {"path": "/ready", "hits": 1, "seen": "", "header": "", "status": 200}
    after = {**before, "hits": 2}
    measure = Mock(side_effect=[before, {"status": 200}, after, {"status": "closed"}, after])
    assert not _abort_seen(measure, "Response")
    with pytest.raises(AssertionError):
        _abort_seen(measure, "Response")


def test_curl_probe_preserves_leading_whitespace(monkeypatch):
    result = Mock(
        side_effect=[
            SimpleNamespace(stdout="192.0.2.1\n"),
            SimpleNamespace(stdout="  unexpected whitespace\n503"),
        ]
    )
    monkeypatch.setattr(helpers.subprocess, "run", result)
    assert http("lab", "server") == ("503", "  unexpected whitespace")


def test_block_guest_requires_exact_node_and_uid_before_mounting():
    node = SimpleNamespace(metadata=SimpleNamespace(name="chaoskit-block", uid="ours"))
    _require_guest([node], "ours")
    for nodes, uid in [([], "ours"), ([node, node], "ours"), ([node], ""), ([node], "other")]:
        with pytest.raises(pytest.fail.Exception):
            _require_guest(nodes, uid)
    node.metadata.name = "production"
    with pytest.raises(pytest.fail.Exception):
        _require_guest([node], "ours")
    spec = _reader_pod()["spec"]
    assert spec["restartPolicy"] == "Never"
    (reader,) = spec["containers"]
    assert all(mount.get("readOnly") for mount in reader["volumeMounts"] if mount["name"] != "work")
    assert reader["securityContext"]["capabilities"]["drop"] == ["ALL"]


@pytest.mark.parametrize(
    "override",
    [
        {"serial": "foreign"},
        {"name": "vda"},
        {"mounted": "252:0"},
        {"device": "252:0", "mounted": "252:0"},
        {"device": "252:32", "mounted": "252:32"},
        {"sectors": 262145},
        {"scheduler": "[none] mq-deadline"},
    ],
)
def test_block_guest_rejects_wrong_shared_or_unsupported_devices(override):
    disks = {"root": "252:0"}
    for name, disk, dev in [("target", "vdb", "252:16"), ("control", "vdc", "252:32")]:
        disks[name] = {
            "serial": f"ck{name}",
            "name": disk,
            "device": dev,
            "mounted": dev,
            "sectors": 262144,
            "scheduler": "[none] ioem-mq",
        }
    _require_test_disks(disks)
    disks["target"].update(override)
    with pytest.raises(pytest.fail.Exception):
        _require_test_disks(disks)


def test_jvm_gc_between_two_poll_windows_is_not_missed(monkeypatch):
    # Reproduce a single explicit collection on the third sample after injection.
    # Fixed-size, disjoint pairs would incorrectly see equal counters (0, 0), (1, 1).
    controller = MagicMock()
    scope = controller.return_value.__enter__.return_value
    monkeypatch.setattr(test_live_jvm, "ChaosController", controller)
    monkeypatch.setattr(test_live_jvm, "assert_deleted", Mock())
    monkeypatch.setattr(test_live_jvm, "time", Mock())
    readings = []

    def sample():
        readings.append(scope.inject.called)
        return test_live_jvm.Sample(7, 11, 100, len(readings), 0, 9 + int(sum(readings) >= 3))

    def bounded(probe, expected, timeout=45):
        assert any(probe() == expected for _ in range(5)), "missed a single GC between polls"

    monkeypatch.setattr(test_live_jvm, "eventually", bounded)
    options = {"selector": helpers.selector("lab", "probe")}
    test_live_jvm.test_process_fault_is_reversible((Mock(), sample, options), "gc")
    assert sum(readings) >= 5
