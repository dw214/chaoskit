"""Kubernetes client for Chaos Mesh custom resources."""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

from kubernetes import client
from kubernetes import config as k8s_config
from kubernetes.client.exceptions import ApiException
from urllib3 import exceptions as transport

from chaos_sdk.config import ChaosSettings, config
from chaos_sdk.exceptions import (
    ChaosMeshConnectionError,
    ChaosResourceNotFoundError,
    ExperimentAlreadyExistsError,
    ExperimentCreateUncertainError,
    ExperimentReplacedError,
    ExperimentTimeoutError,
)

logger = logging.getLogger(__name__)

Resource = Dict[str, Any]
REQUEST_ID_ANNOTATION = "chaos-sdk.io/request-id"
_REQUEST_ERRORS = (ApiException, transport.HTTPError, ConnectionError, TimeoutError)


def _metadata(resource: Any) -> Resource:
    metadata = resource.get("metadata") if isinstance(resource, dict) else None
    return metadata if isinstance(metadata, dict) else {}


def _transient(error: BaseException) -> bool:
    if isinstance(error, ApiException):
        # Kubernetes also uses 0 for TLS and request encoding failures.
        return error.status in {408, 429, 500, 502, 503, 504}
    reason = error.reason if isinstance(error, transport.MaxRetryError) else error
    return isinstance(
        reason, (ConnectionError, TimeoutError, transport.TimeoutError, transport.ProtocolError)
    )


def _backoff(error: BaseException, delay: float, settings: ChaosSettings) -> float:
    """Kubernetes may suggest a minimum retry delay in seconds."""
    if isinstance(error, ApiException) and error.headers:
        try:
            delay = max(delay, int(error.headers.get("Retry-After", 0)))
        except (TypeError, ValueError):
            pass
    return min(settings.retry_max_wait, max(settings.retry_min_wait, delay))


def _request_timeout(
    limit: float, deadline: Optional[float], operation: str
) -> Tuple[float, float]:
    """Budget connect and read separately. Kubernetes 28 ignores a single float."""
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ExperimentTimeoutError(f"Deadline exceeded trying to {operation}")
        limit = min(limit, remaining / 2)
    return limit, limit


class ChaosClient:
    """Use explicit credentials first, otherwise try in-cluster and then local config.

    An injected ApiClient retains its transport settings and remains caller-owned.
    """

    # Some consumers subclass ChaosClient and only initialize custom_api.
    _settings: Optional[ChaosSettings] = None
    _owned_client: Optional[client.ApiClient] = None

    def __init__(
        self,
        kubeconfig_path: Optional[str] = None,
        *,
        api_client: Optional[client.ApiClient] = None,
        settings: Optional[ChaosSettings] = None,
    ) -> None:
        self._settings = settings or config.snapshot()
        if kubeconfig_path is not None:
            if api_client is not None:
                raise ValueError("Use either kubeconfig_path or api_client")
            self._settings = replace(self._settings, kubeconfig_path=kubeconfig_path)
        if api_client is None:
            api_client = self._new_api_client(self._settings.kubeconfig_path)
            self._owned_client = api_client
        self.custom_api = client.CustomObjectsApi(api_client=api_client)

    @property
    def settings(self) -> ChaosSettings:
        """The settings snapshot for this client."""
        if self._settings is None:
            # Adapters without a super().__init__ call bind on first use.
            self._settings = config.snapshot()
        return self._settings

    @staticmethod
    def _new_api_client(kube_path: Optional[str]) -> client.ApiClient:
        configuration = client.Configuration()
        # The SDK owns retries so urllib3 must not multiply attempts and waits.
        configuration.retries = 0
        try:
            if kube_path is None:
                try:
                    k8s_config.load_incluster_config(client_configuration=configuration)
                except k8s_config.ConfigException:
                    logger.debug("No in-cluster config, trying local kubeconfig")
                else:
                    return client.ApiClient(configuration=configuration)

            k8s_config.load_kube_config(
                config_file=kube_path, client_configuration=configuration, persist_config=False
            )
            return client.ApiClient(configuration=configuration)
        except Exception as error:
            raise ChaosMeshConnectionError("Failed to load Kubernetes configuration") from error

    def close(self) -> None:
        """Release only connection pools created by this SDK."""
        if self._owned_client is not None:
            self._owned_client.close()
            self._owned_client.rest_client.pool_manager.clear()
            self._owned_client = None

    def _request(
        self,
        action: str,
        method: Callable[..., object],
        kind: str,
        namespace: str,
        *,
        deadline: Optional[float] = None,
        retryable: bool = True,
        **params: Any,
    ) -> Resource:
        settings = self.settings
        delay = settings.retry_backoff_multiplier
        name = params.get("name") or _metadata(params.get("body")).get("name")
        target = f"{kind}/{name}" if name else kind
        operation = f"{action} {target} in namespace {namespace}"
        attempt = 0
        while True:
            attempt += 1
            try:
                response = method(
                    group=settings.api_group,
                    version=settings.api_version,
                    namespace=namespace,
                    plural=kind.lower(),
                    _request_timeout=_request_timeout(
                        settings.request_timeout, deadline, operation
                    ),
                    **params,
                )
                # Newer generated clients annotate all custom-object responses as object.
                return cast(Resource, response)
            except _REQUEST_ERRORS as error:
                status = error.status if isinstance(error, ApiException) else None
                if status == 404 and action == "get":
                    raise ChaosResourceNotFoundError(
                        f"{target} not found in {namespace}"
                    ) from error
                if status == 404 and action == "delete":
                    return {}
                if status == 409 and action == "create":
                    raise ExperimentAlreadyExistsError(
                        f"{target} already exists in {namespace}"
                    ) from error
                if not retryable or not _transient(error) or attempt >= settings.retry_max_attempts:
                    detail = (
                        f"HTTP {status} - {error.reason}"
                        if isinstance(error, ApiException)
                        else type(error).__name__
                    )
                    raise ChaosMeshConnectionError(f"Failed to {operation}: {detail}") from error

                wait = _backoff(error, delay, settings)
                if deadline is not None:
                    wait = min(wait, max(0.0, deadline - time.monotonic()))
                logger.warning("Retrying %s in %.2fs after attempt %d", operation, wait, attempt)
                time.sleep(wait)
                delay = min(2 * delay, settings.retry_max_wait)

    def _recover_create(
        self, kind: str, namespace: str, name: str, request_id: str
    ) -> Optional[Resource]:
        try:
            current = self.get_chaos_resource(kind, namespace, name)
        except ChaosResourceNotFoundError:
            return None
        metadata = _metadata(current)
        if not metadata:
            raise ChaosMeshConnectionError(f"Missing metadata for {kind}/{name} in {namespace}")
        annotations = metadata.get("annotations") or {}
        if annotations.get(REQUEST_ID_ANNOTATION) != request_id:
            raise ExperimentAlreadyExistsError(f"{kind}/{name} already exists in {namespace}")
        return current

    def dry_run_chaos_resource(self, kind: str, namespace: str, body: Resource) -> Resource:
        """Run server-side defaulting and admission without persisting an experiment."""
        return self._request(
            "create",
            self.custom_api.create_namespaced_custom_object,
            kind,
            namespace,
            body=body,
            dry_run="All",
        )

    def create_chaos_resource(self, kind: str, namespace: str, body: Resource) -> Resource:
        """Recover a lost POST response only when our request ID proves ownership."""
        metadata = _metadata(body)
        name = metadata.get("name")
        if not name:
            # generateName requests cannot safely be repeated or looked up.
            return self._request(
                "create",
                self.custom_api.create_namespaced_custom_object,
                kind,
                namespace,
                retryable=False,
                body=body,
            )

        request_id = uuid.uuid4().hex
        annotations = {**(metadata.get("annotations") or {}), REQUEST_ID_ANNOTATION: request_id}
        payload = {**body, "metadata": {**metadata, "annotations": annotations}}
        uncertain = False

        def submit(**params: Any) -> Resource:
            nonlocal uncertain
            try:
                return cast(Resource, self.custom_api.create_namespaced_custom_object(**params))
            except _REQUEST_ERRORS as error:
                status = error.status if isinstance(error, ApiException) else None
                # A shared transport (e.g. a runner's urllib3 Retry policy) may
                # replay POST internally and surface only the resulting 409.
                replay_possible = uncertain or self._owned_client is None
                if not (
                    (_transient(error) and status != 429) or (status == 409 and replay_possible)
                ):
                    raise
                uncertain = True
                # The preceding request may still commit after a 404. Probe
                # again if a later POST reports a conflict for the same name.
                current = self._recover_create(kind, namespace, name, request_id)
                if current is None:
                    raise
                return current

        try:
            created = self._request("create", submit, kind, namespace, body=payload)
        except (KeyboardInterrupt, SystemExit) as stop:
            # Keep the original cancellation visible to the runner. The POST
            # may already be committed, so retain the token for scope cleanup.
            raise stop from ExperimentCreateUncertainError(
                f"Interrupted creation of {kind}/{name} in {namespace}", request_id
            )
        except ChaosMeshConnectionError as error:
            if not uncertain:
                raise
            raise ExperimentCreateUncertainError(
                f"Cannot verify creation of {kind}/{name} in {namespace}: {error}", request_id
            ) from error
        uid = _metadata(created).get("uid")
        if not isinstance(uid, str) or not uid:
            raise ExperimentCreateUncertainError(
                f"Missing UID in create response for {kind}/{name} in {namespace}", request_id
            )
        return created

    def get_chaos_resource(
        self, kind: str, namespace: str, name: str, *, deadline: Optional[float] = None
    ) -> Resource:
        """Fetch a resource, optionally bounded by a monotonic polling deadline."""
        return self._request(
            "get",
            self.custom_api.get_namespaced_custom_object,
            kind,
            namespace,
            name=name,
            deadline=deadline,
        )

    def _current_uid(self, kind: str, namespace: str, name: str) -> Optional[str]:
        try:
            uid = _metadata(self.get_chaos_resource(kind, namespace, name)).get("uid")
        except ChaosResourceNotFoundError:
            return None
        if not isinstance(uid, str) or not uid:
            raise ChaosMeshConnectionError(f"Cannot verify UID for {namespace}/{kind}/{name}")
        return uid

    def _delete_preconditions(
        self,
        kind: str,
        namespace: str,
        name: str,
        uid: Optional[str],
        resource_version: Optional[str],
    ) -> Optional[Dict[str, str]]:
        """Resolve by name once, before any SDK or transport retries."""
        if resource_version == "":
            raise ValueError("resource_version must be non-empty")
        if uid is None:
            uid = self._current_uid(kind, namespace, name)
            if uid is None:
                return None
        elif not uid:
            raise ValueError("uid must be non-empty")
        conditions = {"uid": uid}
        if resource_version:
            conditions["resourceVersion"] = resource_version
        return conditions

    def delete_chaos_resource(
        self,
        kind: str,
        namespace: str,
        name: str,
        *,
        uid: Optional[str] = None,
        resource_version: Optional[str] = None,
    ) -> None:
        """A UID guards against replacement. A version also guards against intervening edits."""
        conditions = self._delete_preconditions(kind, namespace, name, uid, resource_version)
        if conditions is None:
            return
        expected_uid = conditions["uid"]

        def submit(**kwargs: Any) -> Resource:
            try:
                return cast(Resource, self.custom_api.delete_namespaced_custom_object(**kwargs))
            except ApiException as error:
                if error.status != 409:
                    raise
                observed = self._current_uid(kind, namespace, name)
                if observed is None:
                    return {}
                if observed == expected_uid:
                    # A version conflict on the same resource requires a fresh decision.
                    raise
                raise ExperimentReplacedError(
                    f"UID changed for {kind}/{name} in {namespace}"
                ) from error

        self._request(
            "delete", submit, kind, namespace, name=name, body={"preconditions": conditions}
        )

    def list_chaos_resources(
        self, kind: str, namespace: str, label_selector: str = ""
    ) -> List[Resource]:
        response = self._request(
            "list",
            self.custom_api.list_namespaced_custom_object,
            kind,
            namespace,
            label_selector=label_selector,
        )
        return cast(List[Resource], response.get("items", []))
