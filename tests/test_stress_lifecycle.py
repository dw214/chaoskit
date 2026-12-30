"""Fault-specific lifecycle guarantees, including a controller that reports a no-op."""

from unittest.mock import Mock

import pytest

from chaos_sdk import (
    ChaosClient,
    ChaosController,
    ChaosManager,
    ChaosResourceNotFoundError,
    ChaosSelector,
    CPUStressor,
    ExperimentFailedError,
    MemoryStressor,
    StressChaos,
    ValidationError,
)

SELECTOR = ChaosSelector.from_pods("lab", ["target"])


@pytest.fixture
def client():
    client = Mock(spec=ChaosClient)
    client.create_chaos_resource.return_value = {"metadata": {"uid": "trial"}}
    return client


def _injected(fault, instances):
    return {
        "metadata": {"uid": "trial"},
        "spec": fault.to_crd()["spec"],
        "status": {
            "conditions": [{"type": "AllInjected", "status": "True"}],
            "instances": instances,
        },
    }


@pytest.mark.parametrize("admitted_time", [None, "1s"])
@pytest.mark.parametrize("method", ["dry_run", "apply"])
def test_growth_cannot_turn_into_immediate_allocation(client, method, admitted_time):
    fault = StressChaos.create_memory(SELECTOR, time="5s")
    client.dry_run_chaos_resource.return_value = StressChaos.create_memory(
        SELECTOR, time=admitted_time
    ).to_crd()
    manager = ChaosManager(client)
    with pytest.raises(ValidationError, match=r"stressors\.memory\.time"):
        getattr(manager, method)(fault)
    client.dry_run_chaos_resource.assert_called_once()
    client.create_chaos_resource.assert_not_called()
    if method == "apply":
        manager.delete(fault)
    client.delete_chaos_resource.assert_not_called()


def test_supported_growth_is_checked_before_create_with_the_same_payload(client):
    fault = StressChaos.create_memory(SELECTOR, time="5s")
    client.dry_run_chaos_resource.return_value = fault.to_crd()
    assert ChaosManager(client).apply(fault).uid == "trial"
    assert [request[0] for request in client.mock_calls] == [
        "dry_run_chaos_resource",
        "create_chaos_resource",
    ]
    assert client.dry_run_chaos_resource.call_args == client.create_chaos_resource.call_args


@pytest.mark.parametrize(
    "instances",
    [
        None,
        {},
        {"first": None},
        {"first": {"startTime": "1970-01-01T00:00:00Z"}},
        {"first": {"uid": "42"}, "second": {}},
    ],
)
def test_empty_raw_instances_rollback_even_if_all_injected(client, instances):
    fault = StressChaos.create_raw(SELECTOR, "--cpu 1 --cpu-load 25")
    client.get_chaos_resource.side_effect = [
        _injected(fault, instances),
        ChaosResourceNotFoundError(),
    ]
    probe = Mock(return_value=True)
    with ChaosController(client) as controller:
        with pytest.raises(ExperimentFailedError, match="stressngStressors"):
            controller.inject(fault, verify_effect=probe)
        assert not controller.active_experiments
    client.delete_chaos_resource.assert_called_once_with(
        kind="StressChaos", namespace="default", name=fault.name, uid="trial"
    )
    probe.assert_not_called()
    client.dry_run_chaos_resource.assert_not_called()


@pytest.mark.parametrize(
    "fault,identity",
    [
        (StressChaos.create_cpu(SELECTOR), {"uid": "42"}),
        (StressChaos.create_memory(SELECTOR), {"memoryUid": "43"}),
        (StressChaos.create_raw(SELECTOR, "--cpu 1"), {"uid": "44"}),
        (StressChaos.create_raw(SELECTOR, "--vm 1 --vm-bytes 8M"), {"memoryUid": "45"}),
    ],
)
def test_controller_with_real_instance_can_succeed(client, fault, identity):
    client.get_chaos_resource.return_value = _injected(fault, {"first": identity})
    manager = ChaosManager(client)
    assert manager.wait_for_injection(manager.apply(fault))
    client.dry_run_chaos_resource.assert_not_called()


@pytest.mark.parametrize("partial", [{"uid": "42"}, {"memoryUid": "43"}, {}])
def test_combined_stress_verifies_both_instance_types_on_every_target(client, partial):
    fault = StressChaos.create_combined(SELECTOR, CPUStressor(), MemoryStressor(size="8MiB"))
    instances = {"first": {"uid": "40", "memoryUid": "41"}, "second": partial}
    client.get_chaos_resource.return_value = _injected(fault, instances)
    manager = ChaosManager(client)
    ref = manager.apply(fault)
    with pytest.raises(ExperimentFailedError, match="instance"):
        manager.wait_for_injection(ref)
    instances["second"] = {"uid": "42", "memoryUid": "43"}
    assert manager.wait_for_injection(ref)
