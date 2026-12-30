"""Offline Kubernetes transport, retry and ownership contracts."""

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from unittest.mock import Mock, call

import pytest
from kubernetes import client
from kubernetes import config as k8s_config
from kubernetes.client.rest import ApiException
from urllib3 import HTTPResponse
from urllib3 import exceptions as transport
from urllib3.util.retry import Retry

from chaos_sdk.client import ChaosClient
from chaos_sdk.config import ChaosConfig, ChaosSettings
from chaos_sdk.exceptions import (
    ChaosMeshConnectionError,
    ChaosResourceNotFoundError,
    ExperimentAlreadyExistsError,
    ExperimentCreateUncertainError,
    ExperimentReplacedError,
    ExperimentTimeoutError,
)


class ClusterClient(ChaosClient):
    """An adapter supplies an authenticated API without calling super().__init__."""

    def __init__(self):
        self.custom_api = Mock(spec=client.CustomObjectsApi)


@pytest.fixture
def chaos(monkeypatch):
    monkeypatch.setattr(time, "sleep", Mock())
    return ClusterClient()


@pytest.fixture
def body():
    return {"metadata": {"name": "trial", "annotations": {"existing": "note"}}}


def test_explicit_kubeconfig_isolated_from_incluster_and_default(monkeypatch, tmp_path):
    incluster = Mock()
    monkeypatch.setattr(k8s_config, "load_incluster_config", incluster)
    host = client.Configuration.get_default_copy().host
    config_path = tmp_path / "kubeconfig"
    config_path.write_text(
        json.dumps(
            {
                "current-context": "sandbox",
                "contexts": [{"name": "sandbox", "context": {"cluster": "test"}}],
                "clusters": [{"name": "test", "cluster": {"server": "https://test.invalid"}}],
                "users": [],
            }
        )
    )
    chaos = ChaosClient(str(config_path))
    incluster.assert_not_called()
    api = chaos.custom_api.api_client
    assert api.configuration.host == "https://test.invalid"
    assert client.Configuration.get_default_copy().host == host
    assert api.configuration.retries == 0
    monkeypatch.setattr(api, "close", Mock())
    chaos.close()
    chaos.close()
    api.close.assert_called_once_with()


def test_incluster_then_local_config_only_if_unavailable(monkeypatch):
    incluster = Mock()
    kubeconfig = Mock()
    monkeypatch.setattr(k8s_config, "load_incluster_config", incluster)
    monkeypatch.setattr(k8s_config, "load_kube_config", kubeconfig)
    chaos = ChaosClient()
    incluster.assert_called_once_with(
        client_configuration=chaos.custom_api.api_client.configuration
    )
    kubeconfig.assert_not_called()
    incluster.side_effect = k8s_config.ConfigException("outside cluster")
    other = ChaosClient()
    assert kubeconfig.call_args.kwargs["persist_config"] is False
    assert (
        kubeconfig.call_args.kwargs["client_configuration"]
        is other.custom_api.api_client.configuration
    )
    kubeconfig.side_effect = OSError("bad kubeconfig")
    with pytest.raises(ChaosMeshConnectionError) as error:
        ChaosClient()
    assert isinstance(error.value.__cause__, OSError)


def test_clients_keep_the_settings_they_were_created_with(monkeypatch):
    api = client.ApiClient(client.Configuration(host="https://test.invalid"))
    initial = ChaosClient(api_client=api)
    adapter = ClusterClient()
    assert adapter.settings == initial.settings
    changed = ChaosSettings(api_group="test.invalid", request_timeout=0.5)
    monkeypatch.setattr(ChaosConfig, "snapshot", lambda self: changed)
    other = ChaosClient(api_client=api)
    assert initial.settings.api_group == "chaos-mesh.org"
    assert adapter.settings == initial.settings
    assert other.settings == changed
    assert ClusterClient().settings == changed


def test_real_kubernetes_serializes_timeout_and_delete_precondition(monkeypatch):
    api = client.ApiClient(client.Configuration(host="https://test.invalid"))
    request = Mock(return_value=HTTPResponse(body=b"{}", status=200))
    monkeypatch.setattr(api.rest_client.pool_manager, "request", request)
    monkeypatch.setattr(api, "close", Mock())
    chaos = ChaosClient(api_client=api, settings=ChaosSettings(request_timeout=0.75))
    chaos.delete_chaos_resource("HTTPChaos", "sandbox", "trial", uid="original")
    assert request.call_args.args == (
        "DELETE",
        "https://test.invalid/apis/chaos-mesh.org/v1alpha1/namespaces/sandbox/httpchaos/trial",
    )
    args = request.call_args.kwargs
    assert json.loads(args["body"])["preconditions"] == {"uid": "original"}
    assert args["timeout"].connect_timeout == args["timeout"].read_timeout == 0.75
    chaos.close()
    api.close.assert_not_called()
    with pytest.raises(ValueError):
        ChaosClient("other-config", api_client=api)


def test_http_timeout_after_commit_then_transient_get_recovers_without_replay(monkeypatch):
    """Exercise the Kubernetes and urllib3 stack against a local API server."""
    calls = []
    stored = {}
    done = Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(stored).encode())

        def do_POST(self):
            calls.append("POST")
            stored.update(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            stored["metadata"]["uid"] = "original"
            # Simulate a committed write with a stalled response. Without a
            # read timeout this eventually succeeds, failing the call count.
            if not done.wait(timeout=4):
                self.respond(201)

        def do_GET(self):
            calls.append("GET")
            self.respond(503 if calls.count("GET") == 1 else 200)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:

        def configure(*, client_configuration, **kwargs):
            client_configuration.host = f"http://127.0.0.1:{server.server_port}"
            client_configuration.proxy = None

        monkeypatch.setattr(k8s_config, "load_kube_config", configure)
        settings = ChaosSettings(
            request_timeout=0.35, retry_max_attempts=2, retry_min_wait=0, retry_max_wait=0
        )
        chaos = ChaosClient("local-test", settings=settings)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            result = chaos.create_chaos_resource(
                "PodChaos", "sandbox", {"metadata": {"name": "trial"}}
            )
            assert result["metadata"]["uid"] == "original"
            assert calls == ["POST", "GET", "GET"]
        finally:
            done.set()
            server.shutdown()
            worker.join()
            chaos.close()


def test_injected_transport_replays_post_and_delete_without_adopting_replacement(body):
    """Exercise transparent retries below CustomObjectsApi, as used by shared cluster clients."""
    stored = {}
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(stored).encode())

        def do_POST(self):
            requests.append("POST")
            if stored:
                self.respond(409)
                return
            stored.update(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            stored["metadata"]["uid"] = "original"
            self.close_connection = True  # The write committed, but no response reached the client.

        def do_GET(self):
            requests.append("GET")
            self.respond(200)

        def do_DELETE(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            uid = payload["preconditions"]["uid"]
            requests.append(f"DELETE {uid}")
            if uid != stored["metadata"]["uid"]:
                self.respond(409)
                return
            stored["metadata"] = {"uid": "replacement"}
            self.close_connection = True

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            cfg = client.Configuration(host=f"http://127.0.0.1:{server.server_port}")
            cfg.proxy = None
            cfg.retries = Retry(total=1, allowed_methods=None)
            with client.ApiClient(cfg) as shared:
                sdk = ChaosClient(api_client=shared, settings=ChaosSettings(request_timeout=2))
                created = sdk.create_chaos_resource("PodChaos", "sandbox", body)
                assert created["metadata"]["uid"] == "original"
                with pytest.raises(ExperimentReplacedError):
                    sdk.delete_chaos_resource("PodChaos", "sandbox", "trial")
            assert stored["metadata"]["uid"] == "replacement"
            assert requests == [
                "POST",
                "POST",
                "GET",
                "GET",
                "DELETE original",
                "DELETE original",
                "GET",
            ]
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("status", [0, 400, 401, 403, 422])
def test_permanent_api_errors_are_not_retried(chaos, status):
    api = chaos.custom_api.get_namespaced_custom_object
    api.side_effect = ApiException(status, "SSLError" if status == 0 else "permanent")
    with pytest.raises(ChaosMeshConnectionError, match=str(status)) as error:
        chaos.get_chaos_resource("PodChaos", "sandbox", "trial")
    assert error.value.__cause__ is api.side_effect
    assert api.call_count == 1
    time.sleep.assert_not_called()


def test_404_has_operation_specific_semantics(chaos):
    api = chaos.custom_api
    api.get_namespaced_custom_object.side_effect = ApiException(404)
    api.delete_namespaced_custom_object.side_effect = ApiException(404)
    api.list_namespaced_custom_object.side_effect = ApiException(404)
    with pytest.raises(ChaosResourceNotFoundError):
        chaos.get_chaos_resource("PodChaos", "sandbox", "trial")
    chaos.delete_chaos_resource("PodChaos", "sandbox", "trial")
    with pytest.raises(ChaosMeshConnectionError):
        chaos.list_chaos_resources("PodChaos", "sandbox")
    time.sleep.assert_not_called()


@pytest.mark.parametrize(
    "current,error",
    [
        ({"metadata": {"uid": "successor"}}, ExperimentReplacedError),
        ({"metadata": {"uid": "original"}}, ChaosMeshConnectionError),
        ({"metadata": {}}, ChaosMeshConnectionError),
        (ApiException(403), ChaosMeshConnectionError),
    ],
)
def test_delete_conflict_only_marks_replacement_when_uid_changed(chaos, current, error):
    delete = chaos.custom_api.delete_namespaced_custom_object
    delete.side_effect = ApiException(409)
    get = chaos.custom_api.get_namespaced_custom_object
    get.side_effect = [current]
    with pytest.raises(error):
        chaos.delete_chaos_resource("PodChaos", "sandbox", "trial", uid="original")
    assert delete.call_count == 1
    assert get.call_count == 1


def test_delete_conflict_then_absent_counts_as_deleted(chaos):
    api = chaos.custom_api
    api.delete_namespaced_custom_object.side_effect = ApiException(409)
    api.get_namespaced_custom_object.side_effect = ApiException(404)
    chaos.delete_chaos_resource("PodChaos", "sandbox", "trial", uid="original")
    assert api.delete_namespaced_custom_object.call_count == 1
    assert api.get_namespaced_custom_object.call_count == 1


def test_empty_uid_never_falls_back_to_unconditional_delete(chaos):
    with pytest.raises(ValueError):
        chaos.delete_chaos_resource("PodChaos", "sandbox", "trial", uid="")
    chaos.custom_api.delete_namespaced_custom_object.assert_not_called()


def test_cleanup_preconditions_protect_same_uid_after_status_change(chaos):
    chaos.delete_chaos_resource("PodChaos", "sandbox", "trial", uid="uid", resource_version="23")
    assert chaos.custom_api.delete_namespaced_custom_object.call_args.kwargs["body"] == {
        "preconditions": {"uid": "uid", "resourceVersion": "23"}
    }
    with pytest.raises(ValueError):
        chaos.delete_chaos_resource("PodChaos", "sandbox", "trial", uid="uid", resource_version="")


def test_dry_run_never_retries_as_a_real_create(chaos, body):
    api = chaos.custom_api
    api.create_namespaced_custom_object.side_effect = [ApiException(503), body]
    assert chaos.dry_run_chaos_resource("PodChaos", "sandbox", body) == body
    assert api.create_namespaced_custom_object.call_count == 2
    for attempt in api.create_namespaced_custom_object.call_args_list:
        assert attempt.kwargs["dry_run"] == "All"
    api.get_namespaced_custom_object.assert_not_called()


def test_lost_delete_response_only_retries_with_uid(chaos):
    delete = chaos.custom_api.delete_namespaced_custom_object
    delete.side_effect = [TimeoutError(), ApiException(404)]
    chaos.delete_chaos_resource("PodChaos", "sandbox", "trial", uid="original")
    assert delete.call_count == 2
    assert delete.call_args_list[0] == delete.call_args_list[1]
    assert delete.call_args.kwargs["body"]["preconditions"] == {"uid": "original"}


def test_name_only_delete_resolves_uid_before_any_transport_replay(chaos):
    api = chaos.custom_api
    api.get_namespaced_custom_object.return_value = {"metadata": {"uid": "original"}}
    api.delete_namespaced_custom_object.side_effect = [TimeoutError(), {}]
    chaos.delete_chaos_resource("PodChaos", "sandbox", "trial")
    assert api.get_namespaced_custom_object.call_count == 1
    assert len(api.delete_namespaced_custom_object.call_args_list) == 2
    for request in api.delete_namespaced_custom_object.call_args_list:
        assert request.kwargs["body"]["preconditions"]["uid"] == "original"


def test_name_only_delete_requires_an_observed_uid(chaos):
    api = chaos.custom_api
    api.get_namespaced_custom_object.return_value = {"metadata": {}}
    with pytest.raises(ChaosMeshConnectionError, match="UID"):
        chaos.delete_chaos_resource("PodChaos", "sandbox", "trial")
    api.delete_namespaced_custom_object.assert_not_called()


@pytest.mark.parametrize("hint,wait", [("4", 4), ("3600", 10), ("invalid", 1)])
def test_retry_after_then_success_preserves_list_selector(chaos, hint, wait):
    api = chaos.custom_api.list_namespaced_custom_object
    limited = ApiException(429)
    limited.headers = {"Retry-After": hint}
    api.side_effect = [limited, {"items": [{"metadata": {"name": "trial"}}]}]
    items = chaos.list_chaos_resources("NetworkChaos", "sandbox", label_selector="app=test")
    assert items == [{"metadata": {"name": "trial"}}]
    assert api.call_args.kwargs["label_selector"] == "app=test"
    time.sleep.assert_called_once_with(wait)


@pytest.mark.parametrize(
    "failure",
    [
        ApiException(503),
        transport.ReadTimeoutError(None, "/", "timeout"),
        transport.MaxRetryError(None, "/", transport.ProtocolError("lost response")),
    ],
)
def test_retry_exhaustion_preserves_final_error(chaos, failure):
    get = chaos.custom_api.get_namespaced_custom_object
    get.side_effect = failure
    with pytest.raises(ChaosMeshConnectionError) as error:
        chaos.get_chaos_resource("PodChaos", "sandbox", "trial")
    assert get.call_count == 3
    assert error.value.__cause__ is failure
    assert time.sleep.call_args_list == [call(1), call(2)]


def test_deadline_caps_requests_and_retry_sleep(chaos, monkeypatch):
    get = chaos.custom_api.get_namespaced_custom_object
    get.side_effect = ApiException(503)
    clock = [1.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    time.sleep.side_effect = lambda delay: clock.__setitem__(0, clock[0] + delay)
    with pytest.raises(ExperimentTimeoutError):
        chaos.get_chaos_resource("PodChaos", "sandbox", "trial", deadline=1.5)
    assert get.call_count == 1
    assert sum(get.call_args.kwargs["_request_timeout"]) <= 0.5
    assert clock == [1.5]


def test_ordinary_conflict_does_not_adopt_or_probe_existing_resource(chaos, body):
    chaos._owned_client = Mock()
    api = chaos.custom_api
    api.create_namespaced_custom_object.side_effect = ApiException(409)
    with pytest.raises(ExperimentAlreadyExistsError):
        chaos.create_chaos_resource("PodChaos", "sandbox", body)
    assert api.create_namespaced_custom_object.call_count == 1
    api.get_namespaced_custom_object.assert_not_called()


def test_injected_transport_can_replay_post_and_expose_only_409(chaos, body):
    api = chaos.custom_api
    api.create_namespaced_custom_object.side_effect = ApiException(409)

    def stored(**kwargs):
        metadata = api.create_namespaced_custom_object.call_args.kwargs["body"]["metadata"]
        return {"metadata": {**metadata, "uid": "committed"}}

    api.get_namespaced_custom_object.side_effect = stored
    original = chaos.create_chaos_resource("PodChaos", "sandbox", body)
    assert original["metadata"]["uid"] == "committed"
    assert api.create_namespaced_custom_object.call_count == 1


def test_conflict_from_external_transport_never_adopts_an_unrelated_uid(chaos, body):
    api = chaos.custom_api
    api.create_namespaced_custom_object.side_effect = ApiException(409)
    api.get_namespaced_custom_object.return_value = {"metadata": {"uid": "someone-else"}}
    with pytest.raises(ExperimentAlreadyExistsError):
        chaos.create_chaos_resource("PodChaos", "sandbox", body)


def test_rate_limit_retries_post_without_probing(chaos, body):
    api = chaos.custom_api
    create = api.create_namespaced_custom_object
    created = {"metadata": {"uid": "original"}}
    create.side_effect = [ApiException(429), created]
    assert chaos.create_chaos_resource("PodChaos", "sandbox", body) == created
    assert create.call_args_list[0] == create.call_args_list[1]
    api.get_namespaced_custom_object.assert_not_called()
    time.sleep.assert_called_once_with(1)


def test_direct_denial_has_no_uncertain_side_effects(chaos, body):
    api = chaos.custom_api
    api.create_namespaced_custom_object.side_effect = ApiException(403)
    with pytest.raises(ChaosMeshConnectionError) as error:
        chaos.create_chaos_resource("PodChaos", "sandbox", body)
    assert not isinstance(error.value, ExperimentCreateUncertainError)
    api.get_namespaced_custom_object.assert_not_called()


def test_lost_create_response_recovered_without_replay(chaos, body):
    api = chaos.custom_api
    create = api.create_namespaced_custom_object
    create.side_effect = transport.ProtocolError("response lost")

    def lookup(**kwargs):
        metadata = create.call_args.kwargs["body"]["metadata"]
        return {"metadata": {**metadata, "uid": "original"}}

    api.get_namespaced_custom_object.side_effect = lookup
    result = chaos.create_chaos_resource("PodChaos", "sandbox", body)
    assert create.call_count == 1
    assert result["metadata"]["annotations"]["existing"] == "note"
    assert result["metadata"]["annotations"]["chaos-sdk.io/request-id"]
    assert body["metadata"]["annotations"] == {"existing": "note"}


@pytest.mark.parametrize("response", [None, {}, {"metadata": None}, {"metadata": {"uid": ""}}])
def test_missing_uid_after_success_preserves_request_id_for_cleanup(chaos, body, response):
    create = chaos.custom_api.create_namespaced_custom_object
    create.return_value = response
    with pytest.raises(ExperimentCreateUncertainError, match="UID") as error:
        chaos.create_chaos_resource("PodChaos", "sandbox", body)
    assert create.call_count == 1
    sent = create.call_args.kwargs["body"]["metadata"]["annotations"]
    assert error.value.request_id == sent["chaos-sdk.io/request-id"]


def test_unreadable_probe_after_lost_response_preserves_request_id(chaos, body):
    api = chaos.custom_api
    api.create_namespaced_custom_object.side_effect = TimeoutError()
    api.get_namespaced_custom_object.return_value = None
    with pytest.raises(ExperimentCreateUncertainError, match="trial"):
        chaos.create_chaos_resource("PodChaos", "sandbox", body)
    assert api.create_namespaced_custom_object.call_count == 1


def test_late_create_conflict_checks_request_identity(chaos, body):
    api = chaos.custom_api
    create = api.create_namespaced_custom_object
    create.side_effect = [ApiException(504), ApiException(409)]
    api.get_namespaced_custom_object.side_effect = [ApiException(404), body]
    with pytest.raises(ExperimentAlreadyExistsError):
        chaos.create_chaos_resource("PodChaos", "sandbox", body)
    assert api.get_namespaced_custom_object.call_count == 2
    assert create.call_args_list[0] == create.call_args_list[1]


@pytest.mark.parametrize("status,posts,gets", [(403, 1, 1), (503, 1, 3), (404, 3, 3)])
def test_unconfirmed_create_keeps_recovery_id(chaos, body, status, posts, gets):
    api = chaos.custom_api
    create = api.create_namespaced_custom_object
    create.side_effect = ApiException(504)
    api.get_namespaced_custom_object.side_effect = ApiException(status)
    with pytest.raises(ExperimentCreateUncertainError, match="trial") as error:
        chaos.create_chaos_resource("PodChaos", "sandbox", body)
    sent = create.call_args.kwargs["body"]["metadata"]["annotations"]
    assert error.value.request_id == sent["chaos-sdk.io/request-id"]
    assert isinstance(error.value.__cause__, ChaosMeshConnectionError)
    assert create.call_count == posts
    assert api.get_namespaced_custom_object.call_count == gets


def test_generated_name_is_not_retried_after_lost_response(chaos):
    create = chaos.custom_api.create_namespaced_custom_object
    create.side_effect = TimeoutError()
    with pytest.raises(ChaosMeshConnectionError):
        chaos.create_chaos_resource("PodChaos", "sandbox", {"metadata": {"generateName": "trial-"}})
    assert create.call_count == 1
