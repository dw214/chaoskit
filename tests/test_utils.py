"""Parsing and explicitly scoped recovery operations."""

from copy import deepcopy
from unittest.mock import Mock, call

import pytest

from chaos_sdk import SUPPORTED_KINDS
from chaos_sdk.exceptions import ChaosMeshConnectionError, CleanupError
from chaos_sdk.utils import (
    cleanup_orphaned_experiments,
    generate_unique_name,
    parse_duration,
    validate_network_param_format,
    validate_percentage,
)


def test_large_parallel_batches_have_enough_entropy(monkeypatch):
    monkeypatch.setattr("chaos_sdk.utils.time.time", lambda: 42)
    names = {generate_unique_name() for _ in range(2048)}
    assert len(names) == 2048
    assert all(name.startswith("chaos-42-") for name in names)


@pytest.mark.parametrize(
    "duration, seconds",
    [
        ("1h30m", 5400),
        ("300ms", 0.3),
        ("1.5m2s", 92),
        ("1ns", 1e-9),
        ("1us", 1e-6),
        ("1µs", 1e-6),
        ("1h1m0.5s", 3660.5),
        ("0s", 0),
    ],
)
def test_duration(duration, seconds):
    assert parse_duration(duration) == seconds
    if isinstance(seconds, int):
        assert isinstance(parse_duration(duration), int)


@pytest.mark.parametrize("value", ["1", "", "1d", "-1s", "1s\n", "1h 2m", "1m4", "99999999h"])
def test_invalid_duration(value):
    with pytest.raises(ValueError, match="duration"):
        parse_duration(value)


@pytest.mark.parametrize("value", ["1.5ms", "100us", "1h", "0ms"])
def test_valid_network_duration(value):
    assert validate_network_param_format(value) == value


@pytest.mark.parametrize("value", ["1s\n", "-1s", "1s1m", "no", "5"])
def test_invalid_network_duration(value):
    with pytest.raises(ValueError, match="latency"):
        validate_network_param_format(value, "latency")


@pytest.mark.parametrize("value", ["100.01", "-1", "1_0", "inf", "nan", "5\n", "", None])
def test_invalid_percentage(value):
    with pytest.raises(ValueError, match="loss"):
        validate_percentage(value, "loss")


@pytest.mark.parametrize("value", ["100", "0", "0.5"])
def test_valid_percentage(value):
    assert validate_percentage(value) == value


def recovered(name="old"):
    return {
        "metadata": {
            "name": name,
            "namespace": "lab",
            "uid": "uid-" + name,
            "resourceVersion": "23",
            "labels": {"app.kubernetes.io/managed-by": "chaos-sdk"},
        },
        "status": {
            "experiment": {"desiredPhase": "Stop"},
            "conditions": [{"type": "AllRecovered", "status": "True"}],
        },
    }


def test_cleanup_previews_only_recovered_sdk_experiments():
    client = Mock()
    live = recovered("live")
    live["status"]["experiment"]["desiredPhase"] = "Run"
    pending = recovered("pending")
    pending["status"]["conditions"][0]["status"] = "False"
    foreign = recovered("foreign")
    foreign["metadata"]["labels"].clear()
    other = recovered("other")
    other["metadata"]["namespace"] = "elsewhere"
    deleting = recovered("deleting")
    deleting["metadata"]["deletionTimestamp"] = "now"
    unnamed = recovered()
    del unnamed["metadata"]["name"]
    resources = [recovered(), live, pending, foreign, other, deleting, unnamed, {}]
    before = deepcopy(resources)
    client.list_chaos_resources.side_effect = [resources, [], []] * 2
    assert cleanup_orphaned_experiments(client, "lab") == 1
    client.delete_chaos_resource.assert_not_called()
    assert cleanup_orphaned_experiments(client, "lab", "run=42", dry_run=False) == 1
    assert resources == before
    for kind in ("PodChaos", "NetworkChaos", "HTTPChaos"):
        client.list_chaos_resources.assert_any_call(
            kind=kind,
            namespace="lab",
            label_selector="app.kubernetes.io/managed-by=chaos-sdk,run=42",
        )
    client.delete_chaos_resource.assert_called_once_with(
        "PodChaos", "lab", "old", uid="uid-old", resource_version="23"
    )


def test_cleanup_continues_after_errors_and_reports_each_failure():
    client = Mock()
    missing_uid = recovered("unsafe")
    del missing_uid["metadata"]["uid"]
    client.list_chaos_resources.side_effect = [
        [recovered(), missing_uid, recovered("second")],
        ChaosMeshConnectionError("list failed"),
        [recovered("third")],
    ]
    client.delete_chaos_resource.side_effect = [ChaosMeshConnectionError("failed"), None, None]
    with pytest.raises(CleanupError) as error:
        cleanup_orphaned_experiments(client, "lab", dry_run=False)
    assert len(error.value.failures) == 3
    assert client.delete_chaos_resource.call_args_list == [
        call("PodChaos", "lab", "old", uid="uid-old", resource_version="23"),
        call("PodChaos", "lab", "second", uid="uid-second", resource_version="23"),
        call("HTTPChaos", "lab", "third", uid="uid-third", resource_version="23"),
    ]


def test_legacy_cleanup_does_not_require_new_rbac_permissions():
    client = Mock()
    client.list_chaos_resources.return_value = []
    assert cleanup_orphaned_experiments(client) == 0
    calls = client.list_chaos_resources.call_args_list
    assert [args.kwargs["kind"] for args in calls] == ["PodChaos", "NetworkChaos", "HTTPChaos"]


@pytest.mark.parametrize("kinds", [SUPPORTED_KINDS, ("IOChaos",), ["JVMChaos", "DNSChaos"]])
def test_explicit_cleanup_kinds(kinds):
    client = Mock()
    client.list_chaos_resources.return_value = [recovered()]
    assert cleanup_orphaned_experiments(client, "lab", kinds=kinds, dry_run=False) == len(kinds)
    assert client.delete_chaos_resource.call_args_list == [
        call(kind, "lab", "old", uid="uid-old", resource_version="23") for kind in kinds
    ]


@pytest.mark.parametrize(
    "kinds", [[], "DNSChaos", ["IOChaos", "KernelChaos"], ["TimeChaos", "TimeChaos"]]
)
def test_invalid_cleanup_scope_is_rejected_before_any_request(kinds):
    client = Mock()
    with pytest.raises(ValueError, match="kinds"):
        cleanup_orphaned_experiments(client, "lab", kinds=kinds, dry_run=False)
    assert not client.mock_calls
