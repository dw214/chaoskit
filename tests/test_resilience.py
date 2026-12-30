"""Offline interruption, recovery and contention tests using the real SDK request path."""

import gc
import weakref
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from threading import Barrier, Lock
from unittest.mock import Mock

import pytest
from kubernetes.client.exceptions import ApiException

from chaos_sdk import (
    ChaosClient,
    ChaosController,
    ChaosSelector,
    CleanupError,
    ExperimentAlreadyExistsError,
    ExperimentTimeoutError,
    HTTPChaos,
    NetworkChaos,
    PodChaos,
)
from chaos_sdk.utils import cleanup_orphaned_experiments


class MemoryAPI:
    """Model the API server's atomic create and conditional delete, without sockets."""

    def __init__(self):
        self.objects = {}
        self.deleted = []
        self._ids = count(1)
        self._lock = Lock()

    def create_namespaced_custom_object(self, *, plural, namespace, body, **kwargs):
        key = plural, namespace, body["metadata"]["name"]
        with self._lock:
            if key in self.objects:
                raise ApiException(409)
            uid = str(next(self._ids))
            self.objects[key] = {
                **body,
                "metadata": {**body["metadata"], "uid": uid, "resourceVersion": uid},
                "status": {"conditions": [{"type": "AllInjected", "status": "True"}]},
            }
            return self.objects[key]

    def get_namespaced_custom_object(self, *, plural, namespace, name, **kwargs):
        with self._lock:
            item = self.objects.get((plural, namespace, name))
            if item is None:
                raise ApiException(404)
            return item

    def list_namespaced_custom_object(self, *, plural, namespace, **kwargs):
        with self._lock:
            return {"items": [v for k, v in self.objects.items() if k[:2] == (plural, namespace)]}

    def delete_namespaced_custom_object(self, *, plural, namespace, name, body, **kwargs):
        key = plural, namespace, name
        with self._lock:
            if key not in self.objects:
                raise ApiException(404)
            metadata = self.objects[key]["metadata"]
            conditions = body["preconditions"]
            assert conditions["uid"]
            if any(metadata[field] != value for field, value in conditions.items()):
                raise ApiException(409)
            self.deleted.append(metadata["uid"])
            del self.objects[key]
            return {}


class RunnerClient(ChaosClient):
    """Inject the custom API without loading credentials in the adapter."""

    def __init__(self):
        self.custom_api = MemoryAPI()


@pytest.fixture
def client():
    return RunnerClient()


@pytest.fixture
def clock(monkeypatch):
    # The manager and HTTP retry loop must observe the same monotonic budget.
    timer = Mock()
    timer.elapsed = 0
    timer.monotonic.side_effect = lambda: timer.elapsed

    def advance(seconds):
        timer.elapsed += seconds

    timer.sleep.side_effect = advance
    monkeypatch.setattr("chaos_sdk.manager.time", timer)
    monkeypatch.setattr("chaos_sdk.client.time", timer)
    return timer


def failure(name="stop"):
    return PodChaos.pod_failure(
        ChaosSelector.from_pods("lab", ["worker-0"]), namespace="lab", name=name, duration="24h"
    )


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("committed", [True, False], ids=["our-write", "foreign-write"])
def test_runner_exit_during_post_only_cleans_the_matching_request(
    client, monkeypatch, interrupt, committed
):
    api = client.custom_api
    create = api.create_namespaced_custom_object
    stopped = interrupt("runner exiting")
    if not committed:
        client.create_chaos_resource("PodChaos", "lab", failure().to_crd())

    def interrupted_post(**kwargs):
        if committed:
            create(**kwargs)
        raise stopped

    monkeypatch.setattr(api, "create_namespaced_custom_object", interrupted_post)
    with pytest.raises(interrupt) as caught:
        with ChaosController(client) as scope:
            scope.inject(failure())
    assert caught.value is stopped
    assert not scope.active_experiments
    assert api.deleted == (["1"] if committed else [])
    assert len(api.objects) == (0 if committed else 1)


def test_runner_exit_before_submission_never_probes_or_deletes_by_name(client):
    stopped = SystemExit(3)
    client.create_chaos_resource = Mock(side_effect=stopped)
    client.custom_api = Mock(spec=MemoryAPI)
    with pytest.raises(SystemExit) as caught:
        with ChaosController(client) as scope:
            scope.inject(failure(), wait=False)
    assert caught.value is stopped
    assert not scope.active_experiments
    assert client.custom_api.mock_calls == []


def test_interrupted_post_remains_tracked_when_initial_ownership_check_fails(client, monkeypatch):
    api = client.custom_api
    create = api.create_namespaced_custom_object
    denied = Mock(side_effect=ApiException(403))
    stopped = KeyboardInterrupt("runner exiting")
    pod = failure()

    def interrupted_post(**kwargs):
        create(**kwargs)
        pod.name = "changed-after-post"
        raise stopped

    with monkeypatch.context() as patch:
        patch.setattr(api, "create_namespaced_custom_object", interrupted_post)
        patch.setattr(api, "get_namespaced_custom_object", denied)
        with pytest.raises(KeyboardInterrupt) as caught:
            with ChaosController(client) as scope:
                scope.inject(pod, wait=False)
        assert caught.value is stopped
        assert denied.call_args.kwargs["name"] == "stop"
        assert scope.active_experiments == [pod]
        assert not api.deleted
    scope.close()
    assert not scope.active_experiments
    assert api.deleted == ["1"]
    assert not api.objects


def test_interrupt_during_probe_rolls_back_only_the_current_fault(client):
    def abort_probe():
        raise KeyboardInterrupt

    with ChaosController(client) as scope:
        earlier = scope.inject(failure("earlier"))
        with pytest.raises(KeyboardInterrupt):
            scope.inject(failure(), verify_effect=abort_probe)
        assert scope.active_experiments == [earlier]
        assert client.custom_api.deleted == ["2"]
    assert client.custom_api.deleted == ["2", "1"]


def test_unavailable_api_then_controller_recovery_checks_effect_only_when_ready(
    client, monkeypatch, clock
):
    with ChaosController(client) as scope:
        pod = scope.inject(failure(), wait=False)
        resource = client.get_chaos_resource(pod.kind, pod.namespace, pod.name)
        ready = resource["status"]["conditions"]
        paused = {"conditions": ready + [{"type": "Paused", "status": "True"}]}
        recovering = {"conditions": ready + [{"type": "AllRecovered", "status": "True"}]}
        get = Mock(
            side_effect=[
                ApiException(503),
                {**resource, "status": paused},
                {**resource, "status": recovering},
                resource,
            ]
        )
        probe = Mock(return_value=True)
        with monkeypatch.context() as patch:
            patch.setattr(client.custom_api, "get_namespaced_custom_object", get)
            assert scope.manager.wait_for_injection(
                pod, timeout=5, poll_interval=1, verify_effect=probe
            )
        assert get.call_count == 4
        assert clock.elapsed == 3
        probe.assert_called_once_with()


def test_stalled_finalizer_survives_close_and_can_be_retried(client, monkeypatch, clock):
    scope = ChaosController(client)
    pod = scope.inject(failure())
    current = client.get_chaos_resource(pod.kind, pod.namespace, pod.name)

    def defer_delete(**kwargs):
        current["metadata"]["deletionTimestamp"] = "2026-12-29T00:00:00Z"
        return current

    with monkeypatch.context() as patch:
        patch.setattr(client.custom_api, "delete_namespaced_custom_object", defer_delete)
        with pytest.raises(CleanupError) as caught:
            scope.close()
    assert isinstance(caught.value.failures["lab/PodChaos/stop"], ExperimentTimeoutError)
    assert scope.active_experiments == [pod]
    assert clock.elapsed == 30
    scope.close()
    assert not scope.active_experiments
    assert client.custom_api.deleted == ["1"]


def test_restarted_runner_only_collects_abandoned_fault_after_mesh_recovery(client):
    # Model a lost runner by dropping its scope without invoking __exit__.
    lost = ChaosController(client)
    lost.inject(failure("abandoned"), wait=False)
    del lost
    with ChaosController(client) as replacement:
        live = replacement.inject(failure("current"))
        assert cleanup_orphaned_experiments(client, "lab", dry_run=False) == 0
        abandoned = client.get_chaos_resource("PodChaos", "lab", "abandoned")
        abandoned["status"] = {
            "experiment": {"desiredPhase": "Stop"},
            "conditions": [{"type": "AllRecovered", "status": "True"}],
        }
        assert cleanup_orphaned_experiments(client, "lab") == 1
        assert client.custom_api.deleted == []
        assert cleanup_orphaned_experiments(client, "lab", dry_run=False) == 1
        assert replacement.manager.get_status(live)["conditions"][0]["type"] == "AllInjected"
    assert client.custom_api.deleted == ["1", "2"]


def test_concurrent_controllers_cannot_both_own_the_same_resource(client):
    contenders = 6
    rendezvous = Barrier(contenders, timeout=5)

    def submit(_):
        with ChaosController(client) as scope:
            pod = failure()
            rendezvous.wait()
            try:
                scope.inject(pod, wait=False)
            except ExperimentAlreadyExistsError:
                scope.remove(pod)
            # Hold the winner open until every competing POST has completed.
            rendezvous.wait()
            return len(scope.active_experiments)

    with ThreadPoolExecutor(max_workers=contenders) as pool:
        assert sum(pool.map(submit, range(contenders))) == 1
    assert client.custom_api.deleted == ["1"]
    assert not client.custom_api.objects


def test_repeated_parallel_scopes_release_models_and_reused_resource_names(client):
    workers, rounds = 4, 16
    rendezvous = Barrier(workers, timeout=5)

    def cycles(index):
        refs = []
        namespace = f"lab-{index}"
        args = {"namespace": namespace, "name": "same", "duration": "30s"}
        selector = ChaosSelector.from_pods(namespace, ["worker-0"])
        with ChaosController(client) as scope:
            for _ in range(rounds):
                for model in (
                    PodChaos.pod_failure(selector, **args),
                    NetworkChaos.create_delay(selector, **args),
                    HTTPChaos.create_abort(selector, 8080, **args),
                ):
                    refs.append(weakref.ref(model))
                    scope.inject(model, wait=False)
                    assert scope.manager.wait_for_injection(model)
                rendezvous.wait()
                scope.cleanup_all()
                assert not scope.active_experiments
        return scope, refs

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(cycles, range(workers)))
    gc.collect()
    # Keep managers alive while testing whether they retain old models.
    assert all(ref() is None for _, refs in results for ref in refs)
    assert len(set(client.custom_api.deleted)) == workers * rounds * 3
    assert not client.custom_api.objects
