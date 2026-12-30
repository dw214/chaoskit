"""Lifecycle regressions, including separate submission and wait calls."""

from unittest.mock import Mock, call

import pytest

from chaos_sdk import ChaosController, ChaosManager, ChaosSelector, PodChaos
from chaos_sdk.client import REQUEST_ID_ANNOTATION, ChaosClient
from chaos_sdk.config import ChaosSettings
from chaos_sdk.exceptions import (
    ChaosMeshConnectionError,
    ChaosResourceNotFoundError,
    CleanupError,
    ExperimentAlreadyExistsError,
    ExperimentCreateUncertainError,
    ExperimentFailedError,
    ExperimentReplacedError,
    ExperimentTimeoutError,
)


def condition(kind, status="True", **extra):
    return {"type": kind, "status": status, **extra}


def resource(*conditions, uid="abc", experiment=None):
    return {
        "metadata": {"uid": uid},
        "status": {"conditions": list(conditions), "experiment": experiment},
    }


@pytest.fixture
def client():
    sdk = Mock(spec=ChaosClient)
    sdk.settings = ChaosSettings(wait_timeout=3, poll_interval=2)
    sdk.create_chaos_resource.return_value = resource()
    sdk.get_chaos_resource.side_effect = ChaosResourceNotFoundError()
    return sdk


@pytest.fixture
def pod():
    return PodChaos.pod_failure(
        selector=ChaosSelector.from_pods("test", ["worker-0"]),
        name="runner-stop-42",
        namespace="test",
        duration="24h",
    )


@pytest.fixture
def clock(monkeypatch):
    fake = Mock()
    fake.now = 100.0
    fake.monotonic.side_effect = lambda: fake.now

    def advance(seconds):
        fake.now += seconds

    fake.sleep.side_effect = advance
    monkeypatch.setattr("chaos_sdk.manager.time", fake)
    return fake


def test_two_phase_injection_and_credential_refresh(client, pod, clock):
    client.settings = ChaosSettings(api_group="testing.io", api_version="v2")
    controller = ChaosController(client)
    assert controller.inject(pod, wait=False) is pod
    client.get_chaos_resource.assert_not_called()
    sent = client.create_chaos_resource.call_args.kwargs["body"]
    assert sent["apiVersion"] == "testing.io/v2"
    assert sent["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "chaos-sdk"
    assert sent["spec"]["selector"]["pods"] == {"test": ["worker-0"]}
    assert "labels" not in pod.to_crd()["metadata"]

    refreshed = Mock(spec=ChaosClient)
    refreshed.settings = client.settings
    refreshed.get_chaos_resource.side_effect = [
        resource(condition("AllInjected")),
        ChaosResourceNotFoundError(),
    ]
    controller.manager.client = refreshed
    assert controller.manager.wait_for_injection(pod, timeout=12)
    assert refreshed.get_chaos_resource.call_args.kwargs["deadline"] == 112
    controller.remove(pod)
    assert controller.active_experiments == []
    refreshed.delete_chaos_resource.assert_called_once_with(
        kind="PodChaos", namespace="test", name=pod.name, uid="abc"
    )


def test_controller_uses_creation_identity_after_model_change(client, pod):
    with ChaosController(client) as controller:
        controller.inject(pod, wait=False)
        pod.name = "elsewhere"
        pod.namespace = "other"
    client.delete_chaos_resource.assert_called_once_with(
        kind="PodChaos", namespace="test", name="runner-stop-42", uid="abc"
    )
    client.close.assert_not_called()


def test_failed_create_cannot_remove_another_runs_resource(client, pod):
    client.create_chaos_resource.side_effect = ExperimentAlreadyExistsError("collision")
    with ChaosController(client) as controller:
        with pytest.raises(ExperimentAlreadyExistsError):
            controller.inject(pod)
        controller.remove(pod)
        assert not controller.active_experiments
    client.delete_chaos_resource.assert_not_called()


def test_failed_manager_apply_cannot_delete_a_preexisting_name_from_finally(client, pod):
    client.create_chaos_resource.side_effect = ExperimentAlreadyExistsError("collision")
    manager = ChaosManager(client)
    with pytest.raises(ExperimentAlreadyExistsError):
        try:
            manager.apply(pod)
        finally:
            manager.delete(pod)
    client.delete_chaos_resource.assert_not_called()


def test_conflict_on_resubmit_preserves_confirmed_uid(client, pod):
    manager = ChaosManager(client)
    manager.apply(pod)
    client.create_chaos_resource.side_effect = ExperimentAlreadyExistsError("collision")
    with pytest.raises(ExperimentAlreadyExistsError):
        manager.apply(pod)
    manager.delete(pod)
    assert client.delete_chaos_resource.call_args.kwargs["uid"] == "abc"


def test_uncertain_create_uses_submitted_manifest_even_if_model_changes(client, pod):
    def lost(**kwargs):
        pod.name = "edited"
        raise ExperimentCreateUncertainError("lost", "submitted-token")

    def lookup(**kwargs):
        if kwargs["name"] == "edited":
            raise ChaosResourceNotFoundError()
        return {
            "metadata": {"uid": "abc", "annotations": {REQUEST_ID_ANNOTATION: "submitted-token"}}
        }

    client.create_chaos_resource.side_effect = lost
    client.get_chaos_resource.side_effect = lookup
    controller = ChaosController(client)
    with pytest.raises(ExperimentCreateUncertainError):
        controller.inject(pod)
    controller.remove(pod, wait_for_deletion=False)
    client.delete_chaos_resource.assert_called_once_with(
        kind="PodChaos", namespace="test", name="runner-stop-42", uid="abc"
    )


def test_unconfirmed_create_requires_request_id_and_uid_before_cleanup(client, pod):
    client.create_chaos_resource.side_effect = ExperimentCreateUncertainError("lost", "token")
    controller = ChaosController(client)
    with pytest.raises(ExperimentCreateUncertainError):
        controller.inject(pod)
    assert controller.active_experiments == [pod]
    found = resource()
    found["metadata"]["annotations"] = {REQUEST_ID_ANNOTATION: "token"}
    client.get_chaos_resource.side_effect = [found, ChaosResourceNotFoundError()]
    controller.remove(pod)
    client.delete_chaos_resource.assert_called_once_with(
        kind="PodChaos", namespace="test", name=pod.name, uid="abc"
    )
    assert not controller.active_experiments


def test_unconfirmed_create_never_adopts_foreign_resource(client, pod):
    client.create_chaos_resource.side_effect = ExperimentCreateUncertainError("lost", "token")
    client.get_chaos_resource.side_effect = [resource()]
    with pytest.raises(ExperimentCreateUncertainError):
        with ChaosController(client) as controller:
            controller.inject(pod)
    client.delete_chaos_resource.assert_not_called()
    assert not controller.active_experiments


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_invalid_timeout_before_post(client, pod, timeout):
    with pytest.raises(ValueError):
        ChaosController(client).inject(pod, timeout=timeout)
    client.create_chaos_resource.assert_not_called()


@pytest.mark.parametrize("method", ["wait_for_injection", "wait_for_deletion"])
def test_wait_rejects_invalid_poll_interval(method, client, pod):
    with pytest.raises(ValueError):
        getattr(ChaosManager(client), method)(pod, poll_interval=0)
    client.get_chaos_resource.assert_not_called()


def test_wait_handles_missing_and_partial_status(client, pod, clock):
    client.get_chaos_resource.side_effect = [
        ChaosResourceNotFoundError(),
        {"status": None},
        {"status": {"conditions": None}},
        resource(condition("AllRecovered"), condition("AllInjected", "False")),
        resource(condition("AllInjected", True)),
    ]
    manager = ChaosManager(client)
    assert manager.wait_for_injection(pod, timeout=3, poll_interval=0.5)
    assert clock.now == 102
    assert client.get_chaos_resource.call_count == 5


def test_effect_check_runs_after_injection_and_shares_its_deadline(client, pod, clock):
    injected = resource(condition("AllInjected"))
    client.get_chaos_resource.side_effect = [resource(), injected, injected]
    verify = Mock(side_effect=[False, True])
    manager = ChaosManager(client)
    assert manager.wait_for_injection(pod, timeout=5, verify_effect=verify)
    assert verify.call_count == 2
    assert clock.now == 104.0


def test_false_effect_check_rolls_back_even_when_controller_reports_success(client, pod, clock):
    injected = resource(condition("AllInjected"))
    client.get_chaos_resource.side_effect = [injected, injected, ChaosResourceNotFoundError()]
    controller = ChaosController(client)
    with pytest.raises(ExperimentTimeoutError, match="effect"):
        controller.inject(pod, timeout=3, verify_effect=lambda: False)
    assert clock.now == 103.0
    assert not controller.active_experiments
    client.delete_chaos_resource.assert_called_once()


def test_effect_check_failure_propagates_after_rollback(client, pod):
    client.get_chaos_resource.side_effect = [
        resource(condition("AllInjected")),
        ChaosResourceNotFoundError(),
    ]
    verify = Mock(side_effect=RuntimeError("unreachable control"))
    with pytest.raises(RuntimeError, match="unreachable control"):
        ChaosController(client).inject(pod, verify_effect=verify)
    client.delete_chaos_resource.assert_called_once()


def test_invalid_effect_check_does_not_submit_a_fault(client, pod):
    controller = ChaosController(client)
    with pytest.raises(ValueError, match="wait"):
        controller.inject(pod, wait=False, verify_effect=lambda: True)
    with pytest.raises(TypeError, match="callable"):
        controller.inject(pod, verify_effect="yes")
    client.create_chaos_resource.assert_not_called()


def test_slow_effect_check_cannot_return_success_after_deadline(client, pod, clock):
    def verify():
        clock.now += 3
        return True

    client.get_chaos_resource.side_effect = [resource(condition("AllInjected"))]
    with pytest.raises(ExperimentTimeoutError):
        ChaosManager(client).wait_for_injection(pod, timeout=2, verify_effect=verify)
    clock.sleep.assert_not_called()


def test_truthy_results_cannot_pass_an_effect_check_implicitly(client, pod):
    client.get_chaos_resource.side_effect = [resource(condition("AllInjected"))]
    with pytest.raises(TypeError, match="bool"):
        ChaosManager(client).wait_for_injection(pod, verify_effect=lambda: "pending")


def test_deadline_caps_sleep_and_rollback_works_without_context(client, pod, clock):
    client.get_chaos_resource.side_effect = [
        resource(condition("Selected", "False", reason="No matching pods")),
        resource(condition("Selected", "False", reason="No matching pods")),
        ChaosResourceNotFoundError(),
    ]
    controller = ChaosController(client)
    with pytest.raises(ExperimentTimeoutError, match="No matching pods"):
        controller.inject(pod)
    assert clock.sleep.call_args_list == [call(2), call(1)]
    assert not controller.active_experiments
    client.delete_chaos_resource.assert_called_once()


def test_deletion_timeout_is_bounded(client, pod, clock):
    manager = ChaosManager(client)
    client.get_chaos_resource.side_effect = [resource(), resource()]
    with pytest.raises(ExperimentTimeoutError, match="deletion"):
        manager.wait_for_deletion(pod, timeout=1.5, poll_interval=1)
    assert clock.sleep.call_args_list == [call(1), call(0.5)]


@pytest.mark.parametrize("failure", ["Timeout", "Failed", "Finished"])
def test_terminal_condition_wins_regardless_of_order(failure, client, pod, clock):
    client.get_chaos_resource.side_effect = [
        resource(condition("AllInjected"), condition(failure, message="controller stopped"))
    ]
    with pytest.raises(ExperimentFailedError, match="controller stopped"):
        ChaosManager(client).wait_for_injection(pod)
    clock.sleep.assert_not_called()


def test_stopped_experiment_does_not_report_stale_injection(client, pod):
    client.get_chaos_resource.side_effect = [
        resource(condition("AllInjected"), experiment={"desiredPhase": "Stop"})
    ]
    with pytest.raises(ExperimentFailedError, match="Stop"):
        ChaosManager(client).wait_for_injection(pod)


def test_replacement_fails_injection_and_finishes_original_deletion(client, pod):
    manager = ChaosManager(client)
    original = manager.apply(pod)
    successor = resource(condition("AllInjected"), uid="different")
    client.get_chaos_resource.side_effect = [successor, successor]
    with pytest.raises(ExperimentReplacedError):
        manager.wait_for_injection(original)
    assert manager.wait_for_deletion(original)


def test_split_wait_and_delete_by_model_still_use_the_submission_uid(client, pod):
    controller = ChaosController(client)
    controller.inject(pod, wait=False)
    client.get_chaos_resource.side_effect = [resource(condition("AllInjected"), uid="replacement")]
    with pytest.raises(ExperimentReplacedError):
        controller.manager.wait_for_injection(pod)
    pod.name = "unrelated"
    controller.manager.delete(pod)
    client.delete_chaos_resource.assert_called_once_with(
        kind="PodChaos", namespace="test", name="runner-stop-42", uid="abc"
    )


def test_independent_managers_can_submit_the_same_model(client, pod):
    other = Mock(spec=ChaosClient)
    other.create_chaos_resource.return_value = resource(uid="other")
    left, right = ChaosManager(client), ChaosManager(other)
    left.apply(pod)
    right.apply(pod)
    left.delete(pod)
    right.delete(pod)
    assert client.delete_chaos_resource.call_args.kwargs["uid"] == "abc"
    assert other.delete_chaos_resource.call_args.kwargs["uid"] == "other"


def test_preflight_never_tracks_a_submission(client, pod):
    with ChaosController(client) as controller:
        manifest = controller.manager.dry_run(pod)
        assert manifest is client.dry_run_chaos_resource.return_value
        assert not controller.active_experiments
    payload = client.dry_run_chaos_resource.call_args.kwargs["body"]
    assert payload["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "chaos-sdk"
    assert payload["spec"] == pod.to_crd()["spec"]
    client.create_chaos_resource.assert_not_called()
    client.delete_chaos_resource.assert_not_called()


def test_partial_status_and_overdue_response_cannot_wait_again(client, pod, clock):
    def slow_get(**kwargs):
        clock.now += 4
        return resource(None, condition("Selected", "False"))

    client.get_chaos_resource.side_effect = slow_get
    with pytest.raises(ExperimentTimeoutError):
        ChaosManager(client).wait_for_injection(pod)
    clock.sleep.assert_not_called()


def test_last_controller_error_is_visible_after_timeout(client, pod, clock):
    event = {"type": "Failed", "operation": "Apply", "message": "no network device"}
    record = {"events": [event]}
    previous = {"events": [event, {"type": "Succeeded", "operation": "Apply"}]}
    client.get_chaos_resource.side_effect = [
        resource(
            None,
            condition("AllInjected", "False"),
            experiment={"containerRecords": [None, previous, record]},
        )
    ]
    with pytest.raises(ExperimentTimeoutError, match="no network device"):
        ChaosManager(client).wait_for_injection(pod, timeout=1)


def test_explicitly_unselected_experiment_rejects_stale_success(client, pod, clock):
    client.get_chaos_resource.side_effect = [
        resource(condition("AllInjected"), condition("Selected", "False"))
    ]
    with pytest.raises(ExperimentTimeoutError, match="Selected=False"):
        ChaosManager(client).wait_for_injection(pod, timeout=1)


def test_delayed_success_is_not_reported_after_deadline(client, pod, clock):
    def slow_get(**kwargs):
        clock.now += 4
        return resource(condition("AllInjected"))

    client.get_chaos_resource.side_effect = slow_get
    with pytest.raises(ExperimentTimeoutError):
        ChaosManager(client).wait_for_injection(pod)


def test_deleting_experiment_cannot_signal_a_successful_injection(client, pod):
    deleting = resource(condition("AllInjected"))
    deleting["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    client.get_chaos_resource.side_effect = [deleting]
    with pytest.raises(ExperimentFailedError, match="delet"):
        ChaosManager(client).wait_for_injection(pod)


def test_missing_uid_is_not_proof_of_replacement_or_successful_cleanup(client, pod):
    controller = ChaosController(client)
    controller.inject(pod, wait=False)
    client.get_chaos_resource.side_effect = [{"metadata": {}}]
    with pytest.raises(CleanupError):
        controller.cleanup_all()
    assert controller.active_experiments == [pod]


def test_removing_a_different_equal_model_leaves_submission_tracked(client, pod):
    with ChaosController(client) as controller:
        controller.inject(pod, wait=False)
        controller.remove(pod.model_copy(deep=True))
        client.delete_chaos_resource.assert_not_called()
    client.delete_chaos_resource.assert_called_once()


def test_cleanup_is_lifo_and_only_retries_unconfirmed_deletions(client, pod):
    first = pod.model_copy(update={"name": "first"})
    last = pod.model_copy(update={"name": "last"})
    client.delete_chaos_resource.side_effect = [RuntimeError("delete"), None, None, None, None]
    client.get_chaos_resource.side_effect = [
        ChaosResourceNotFoundError(),
        ChaosMeshConnectionError("check"),
        ChaosResourceNotFoundError(),
        ChaosResourceNotFoundError(),
    ]
    with pytest.raises(CleanupError) as error:
        with ChaosController(client) as controller:
            for experiment in (first, pod, last):
                controller.inject(experiment, wait=False)
    assert len(error.value.failures) == 2
    assert controller.active_experiments == [first, last]
    controller.cleanup_all()
    controller.cleanup_all()
    assert not controller.active_experiments
    assert [item.kwargs["name"] for item in client.delete_chaos_resource.call_args_list] == [
        "last",
        pod.name,
        "first",
        "last",
        "first",
    ]


def test_cleanup_never_masks_test_failure(client, pod, caplog):
    client.delete_chaos_resource.side_effect = RuntimeError("cleanup")
    with pytest.raises(AssertionError, match="original failure"):
        with ChaosController(client) as controller:
            controller.inject(pod, wait=False)
            raise AssertionError("original failure")
    assert controller.active_experiments == [pod]
    assert "runner-stop-42" in caplog.text


def test_failed_rollback_is_retryable_and_keeps_injection_error(client, pod):
    client.get_chaos_resource.side_effect = [
        resource(condition("Failed", reason="no target")),
        ChaosResourceNotFoundError(),
    ]
    client.delete_chaos_resource.side_effect = [RuntimeError("cleanup"), None]
    controller = ChaosController(client)
    with pytest.raises(ExperimentFailedError, match="no target"):
        controller.inject(pod)
    assert controller.active_experiments == [pod]
    controller.cleanup_all()
    assert controller.active_experiments == []


def test_remove_without_wait_and_context_exit_do_not_double_delete(client, pod):
    with ChaosController(client) as controller:
        controller.inject(pod, wait=False)
        controller.remove(pod, wait_for_deletion=False)
        controller.remove(pod)
    client.get_chaos_resource.assert_not_called()
    client.delete_chaos_resource.assert_called_once()


def test_externally_replaced_resource_does_not_trigger_unguarded_retry(client, pod):
    client.delete_chaos_resource.side_effect = ExperimentReplacedError()
    with ChaosController(client) as controller:
        controller.inject(pod, wait=False)
    assert not controller.active_experiments
    client.delete_chaos_resource.assert_called_once()
    client.get_chaos_resource.assert_not_called()


@pytest.mark.parametrize("manual", [True, False])
def test_lost_second_attempt_cannot_hide_a_previous_submission(client, pod, manual):
    client.create_chaos_resource.side_effect = [
        resource(),
        ExperimentCreateUncertainError("unconfirmed", "later-request"),
    ]
    client.get_chaos_resource.side_effect = [resource(), ChaosResourceNotFoundError()]
    with ChaosController(client) as controller:
        controller.inject(pod, wait=False)
        with pytest.raises(ExperimentCreateUncertainError):
            controller.inject(pod, wait=False)
        if manual:
            controller.remove(pod)
            assert not controller.active_experiments
    client.delete_chaos_resource.assert_called_once_with(
        kind="PodChaos", namespace="test", name=pod.name, uid="abc"
    )


def test_explicit_config_cannot_be_silently_ignored_by_an_adapter(client):
    with pytest.raises(ValueError):
        ChaosManager(client, kubeconfig_path="other-cluster")


def test_get_status_defaults_to_empty_and_direct_delete_keeps_legacy_api(client, pod):
    manager = ChaosManager(client)
    client.get_chaos_resource.side_effect = [{"status": None}]
    assert manager.get_status(pod) == {}
    manager.delete(pod)
    client.delete_chaos_resource.assert_called_once_with(
        kind="PodChaos", namespace="test", name=pod.name
    )


def test_controller_only_closes_its_own_client_once(client, monkeypatch):
    factory = Mock(return_value=client)
    monkeypatch.setattr("chaos_sdk.manager.ChaosClient", factory)
    with ChaosController(kubeconfig_path="sandbox") as controller:
        assert controller.manager.client is client
    controller.close()
    factory.assert_called_once_with("sandbox", settings=None)
    client.close.assert_called_once()


def test_missing_uid_cannot_be_mistaken_for_successful_creation(client, pod):
    client.create_chaos_resource.return_value = {}
    with pytest.raises(ChaosMeshConnectionError, match="UID"):
        ChaosManager(client).apply(pod)


def test_unknown_response_without_uid_keeps_cleanup_pending(client, pod):
    client.create_chaos_resource.side_effect = ExperimentCreateUncertainError("lost", "token")
    missing_uid = {"metadata": {"annotations": {REQUEST_ID_ANNOTATION: "token"}}}
    client.get_chaos_resource.side_effect = [
        missing_uid,
        ChaosResourceNotFoundError(),
        ChaosResourceNotFoundError(),
    ]
    controller = ChaosController(client)
    with pytest.raises(ExperimentCreateUncertainError):
        controller.inject(pod)
    with pytest.raises(CleanupError):
        controller.cleanup_all()
    assert controller.active_experiments == [pod]
    controller.cleanup_all()
    assert not controller.active_experiments
    client.delete_chaos_resource.assert_not_called()
