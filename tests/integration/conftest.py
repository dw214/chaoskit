"""Explicitly enabled, disposable Kubernetes fixtures, one per test module."""

from uuid import uuid4

import pytest
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from chaos_sdk import ChaosClient, ChaosSettings
from tests.integration.helpers import KUBECONFIG, TIMEOUT, eventually


@pytest.fixture(scope="module")
def isolated_cluster():
    """No fallback to a default cluster. Always delete the exact namespace we created."""
    if not KUBECONFIG:
        pytest.skip("Set CHAOS_SDK_LIVE_KUBECONFIG to a disposable cluster")
    namespace = "chaos-sdk-" + uuid4().hex[:12]
    with config.new_client_from_config(config_file=KUBECONFIG, persist_config=False) as api:
        core = client.CoreV1Api(api)
        sdk = ChaosClient(
            api_client=api, settings=ChaosSettings(wait_timeout=45, poll_interval=0.5)
        )
        created = core.create_namespace(
            {"metadata": {"name": namespace, "annotations": {"chaos-mesh.org/inject": "enabled"}}},
            _request_timeout=TIMEOUT,
        )
        try:
            yield namespace, sdk, core
        finally:
            core.delete_namespace(
                namespace,
                body=client.V1DeleteOptions(
                    preconditions=client.V1Preconditions(uid=created.metadata.uid)
                ),
                _request_timeout=TIMEOUT,
            )

            def namespace_gone():
                try:
                    core.read_namespace(namespace, _request_timeout=TIMEOUT)
                except ApiException as error:
                    if error.status == 404:
                        return True
                    raise
                return False

            eventually(namespace_gone, True, timeout=120)
