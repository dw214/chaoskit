"""Check each supported action and selection mode at the Kubernetes HTTP boundary."""

import json
from collections import Counter
from unittest.mock import Mock

import pytest
from kubernetes import client
from urllib3 import HTTPResponse

from chaos_sdk import (
    SUPPORTED_KINDS,
    BlockChaosAction,
    ChaosClient,
    ChaosManager,
    ChaosMode,
    ChaosSettings,
    DNSChaosAction,
    HTTPChaos,
    HTTPChaosTarget,
    IOChaosAction,
    JVMChaosAction,
    NetworkChaosAction,
    PodChaosAction,
    StressChaos,
)
from tests.fault_matrix import action_matrix


def test_matrix_has_distinct_cases_for_every_action_and_mode():
    # Reordering is nested under delay in the CRD, and rate is a netem option.
    network = {a.value for a in NetworkChaosAction}
    network.remove("reorder")
    network.update({"delay.reorder", "netem.rate"})
    http = {name[len("create_") :] for name in vars(HTTPChaos) if name.startswith("create_")}
    actions = {
        "PodChaos": {a.value for a in PodChaosAction},
        "NetworkChaos": network,
        "HTTPChaos": {f"{target.value}.{action}" for target in HTTPChaosTarget for action in http},
        "IOChaos": {a.value for a in IOChaosAction},
        "BlockChaos": {a.value for a in BlockChaosAction},
        "DNSChaos": {a.value for a in DNSChaosAction},
        "StressChaos": {n[len("create_") :] for n in vars(StressChaos) if n.startswith("create_")},
        "TimeChaos": {"forward", "backward"},
        "JVMChaos": {a.value for a in JVMChaosAction},
    }
    assert set(actions) == set(SUPPORTED_KINDS)
    required = {
        f"{kind}.{action}.{mode.value}"
        for kind, names in actions.items()
        for action in names
        for mode in ChaosMode
    }
    rows = list(action_matrix("lab"))
    assert len(required) == 200
    assert Counter(key for key, _, _ in rows) == Counter(required)
    assert len({model.name for _, model, _ in rows}) == len(rows)
    assert len({(m.kind, json.dumps(spec, sort_keys=True)) for _, m, spec in rows}) == len(rows)


@pytest.mark.parametrize(
    "case_id,fault,expected",
    [
        pytest.param(key, model, spec, id=key)
        for key, model, spec in action_matrix(
            "experiments", source_namespace="workloads", peer_namespace="peers"
        )
    ],
)
def test_action_payload(monkeypatch, case_id, fault, expected):
    # Exercise the real Kubernetes serializer, replacing only the HTTP transport.
    configuration = client.Configuration(host="https://offline.invalid")
    configuration.proxy = None
    with client.ApiClient(configuration) as api:
        request = Mock(return_value=HTTPResponse(body=b'{"metadata":{"uid":"trial"}}', status=201))
        monkeypatch.setattr(api.rest_client.pool_manager, "request", request)
        manager = ChaosManager(ChaosClient(api_client=api, settings=ChaosSettings()))
        assert manager.apply(fault).uid == "trial"

    kind = case_id.split(".")[0]
    request.assert_called_once()
    assert request.call_args.args == (
        "POST",
        f"https://offline.invalid/apis/chaos-mesh.org/v1alpha1/namespaces/experiments/{kind.lower()}",
    )
    payload = json.loads(request.call_args.kwargs["body"])
    assert payload["kind"] == kind
    assert payload["apiVersion"] == "chaos-mesh.org/v1alpha1"
    assert payload["metadata"]["name"] == case_id.lower().replace(".", "-")
    assert payload["metadata"]["namespace"] == "experiments"
    assert payload["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "chaos-sdk"
    assert payload["metadata"]["annotations"]["chaos-sdk.io/request-id"]
    # Canonical JSON distinguishes true from 1 and rejects non-finite numbers.
    assert json.dumps(payload["spec"], sort_keys=True, allow_nan=False) == json.dumps(
        expected, sort_keys=True, allow_nan=False
    )
