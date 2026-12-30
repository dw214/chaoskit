"""Create, observe and delete individual Chaos Mesh experiments."""

from __future__ import annotations

import logging
import time
import weakref
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple, Union

from chaos_sdk.client import REQUEST_ID_ANNOTATION, ChaosClient
from chaos_sdk.config import ChaosSettings, config, validate_seconds
from chaos_sdk.exceptions import (
    ChaosMeshConnectionError,
    ChaosResourceNotFoundError,
    ExperimentCreateUncertainError,
    ExperimentFailedError,
    ExperimentReplacedError,
    ExperimentTimeoutError,
    ValidationError,
)
from chaos_sdk.experiments import injection_error
from chaos_sdk.models.base import BaseChaos
from chaos_sdk.utils import MANAGED_BY_LABEL, MANAGED_BY_VALUE

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExperimentRef:
    """Identity captured at submission, independent of later edits to the model."""

    kind: str
    namespace: str
    name: str
    uid: Optional[str] = None
    request_id: Optional[str] = None

    @property
    def key(self) -> str:
        return f"{self.namespace}/{self.kind}/{self.name}"

    @classmethod
    def from_experiment(
        cls, experiment: BaseChaos, *, request_id: Optional[str] = None
    ) -> "ExperimentRef":
        return cls(experiment.kind, experiment.namespace, experiment.name, request_id=request_id)


Target = Union[BaseChaos, ExperimentRef]


def _last_failure(experiment: Dict[str, Any]) -> str:
    """A per-target failure can be retried by Chaos Mesh. Report it only for diagnostics."""
    for record in experiment.get("containerRecords") or ():
        events = record.get("events") if isinstance(record, dict) else None
        if events and isinstance(events[-1], dict) and events[-1].get("type") == "Failed":
            return str(events[-1].get("message") or "target operation failed")[:500]
    return ""


def _injection_state(key: str, status: Dict[str, Any]) -> Tuple[bool, str]:
    """Evaluate all conditions, which Chaos Mesh may return in any order."""
    conditions = {}
    details = []
    for item in status.get("conditions") or ():
        if not isinstance(item, dict):
            continue
        kind, state = item.get("type"), item.get("status")
        reason = item.get("message") or item.get("reason") or ""
        conditions[kind] = state == "True" or state is True
        if conditions[kind] and kind in ("Failed", "Timeout", "Finished"):
            raise ExperimentFailedError(f"{key} reported {kind}: {reason}")
        details.append(f"{kind}={state} {reason}".strip())

    experiment = status.get("experiment") or {}
    if experiment.get("desiredPhase") == "Stop":
        raise ExperimentFailedError(f"{key} reached Stop before injection was confirmed")
    # AllRecovered can be true before the first injection while pods are being selected.
    injected = (
        conditions.get("AllInjected", False)
        and conditions.get("Selected", True)
        and not conditions.get("Paused")
        and not conditions.get("AllRecovered")
    )
    failure = _last_failure(experiment)
    if failure:
        details.append(failure)
    return injected, ", ".join(details) or "no conditions"


class ChaosManager:
    """Manage individual resources. Use references to distinguish repeated submissions."""

    def __init__(
        self,
        client: Optional[ChaosClient] = None,
        *,
        kubeconfig_path: Optional[str] = None,
        settings: Optional[ChaosSettings] = None,
    ) -> None:
        if client is not None and (kubeconfig_path is not None or settings is not None):
            raise ValueError("Configure the injected ChaosClient directly")
        self._owned_client: Optional[ChaosClient] = None
        if client is None:
            client = self._owned_client = ChaosClient(kubeconfig_path, settings=settings)
        self.client = client
        self._submissions: Dict[
            int, Tuple[weakref.ReferenceType[BaseChaos], Optional[ExperimentRef]]
        ] = {}

    def _remember(self, model: BaseChaos, ref: Optional[ExperimentRef]) -> None:
        # Mutable Pydantic models are unhashable. Associate by identity without
        # retaining old models in a long-lived manager or changing the models.
        identity = id(model)
        submissions = self._submissions
        owner = weakref.ref(model, lambda _: submissions.pop(identity, None))
        submissions[identity] = (owner, ref)

    def reference(self, target: Target) -> ExperimentRef:
        """Resolve the submitted identity, or the current name for an unsubmitted model."""
        if isinstance(target, ExperimentRef):
            return target
        submitted = self._submissions.get(id(target))
        if submitted and submitted[0]() is target:
            if submitted[1] is None:
                raise ChaosResourceNotFoundError(f"No successful submission for {target.name}")
            return submitted[1]
        return ExperimentRef.from_experiment(target)

    @property
    def settings(self) -> ChaosSettings:
        # Legacy adapters may supply only the CRUD methods.
        settings = getattr(self.client, "settings", None)
        return settings if isinstance(settings, ChaosSettings) else config.snapshot()

    def close(self) -> None:
        """Close a client created here, leaving injected and refreshed clients alone."""
        if self._owned_client is not None:
            self._owned_client.close()
            self._owned_client = None

    def _manifest(self, experiment: BaseChaos) -> Dict[str, Any]:
        body = experiment.to_crd(settings=self.settings)
        body["metadata"].setdefault("labels", {})[MANAGED_BY_LABEL] = MANAGED_BY_VALUE
        return body

    def dry_run(self, experiment: BaseChaos) -> Dict[str, Any]:
        """Check API admission and inspect server defaults without injecting a fault."""
        return self._preflight(experiment, self._manifest(experiment))

    def _preflight(self, experiment: BaseChaos, body: Dict[str, Any]) -> Dict[str, Any]:
        required = experiment.admission_requirements(body["spec"])
        admitted = self.client.dry_run_chaos_resource(
            kind=body["kind"], namespace=body["metadata"]["namespace"], body=body
        )
        if required and required != experiment.admission_requirements(admitted.get("spec") or {}):
            raise ValidationError(
                f"{experiment.kind} admission dropped or changed required fields: "
                + ", ".join(required)
            )
        return admitted

    def apply(self, experiment: BaseChaos) -> ExperimentRef:
        """Create an experiment and retain its server-assigned identity in the result."""
        # A finally block may call delete(model) after a validation error or
        # conflict. Do not fall back to another user's resource with that name.
        if id(experiment) not in self._submissions:
            self._remember(experiment, None)
        body = self._manifest(experiment)
        metadata = body["metadata"]
        if experiment.admission_requirements(body["spec"]):
            self._preflight(experiment, body)
        try:
            created = self.client.create_chaos_resource(
                kind=body["kind"], namespace=metadata["namespace"], body=body
            )
        except (ExperimentCreateUncertainError, KeyboardInterrupt, SystemExit) as error:
            pending = (
                error if isinstance(error, ExperimentCreateUncertainError) else error.__cause__
            )
            if isinstance(pending, ExperimentCreateUncertainError):
                self._remember(
                    experiment,
                    ExperimentRef(
                        body["kind"],
                        metadata["namespace"],
                        metadata["name"],
                        request_id=pending.request_id,
                    ),
                )
            raise
        uid = (created.get("metadata") or {}).get("uid")
        ref = ExperimentRef(body["kind"], metadata["namespace"], metadata["name"], uid)
        if not uid:
            raise ChaosMeshConnectionError(f"Missing UID in create response for {ref.key}")
        self._remember(experiment, ref)
        logger.info("Created %s (uid=%s)", ref.key, uid)
        return ref

    def _read(self, ref: ExperimentRef, deadline: Optional[float] = None) -> Dict[str, Any]:
        options = {}
        if deadline is not None and isinstance(self.client, ChaosClient):
            options["deadline"] = deadline
        response = self.client.get_chaos_resource(
            kind=ref.kind, namespace=ref.namespace, name=ref.name, **options
        )
        metadata = response.get("metadata") or {}
        if ref.uid:
            observed = metadata.get("uid")
            if not isinstance(observed, str) or not observed:
                raise ChaosMeshConnectionError(f"Cannot verify UID for {ref.key}")
            if observed != ref.uid:
                raise ExperimentReplacedError(f"UID changed for {ref.key}")
        if ref.request_id:
            token = (metadata.get("annotations") or {}).get(REQUEST_ID_ANNOTATION)
            if token != ref.request_id:
                raise ExperimentReplacedError(f"Request ID changed for {ref.key}")
        return response

    def delete(self, experiment: Target) -> None:
        """Use the submission UID when known. Unsubmitted models address a name directly."""
        try:
            ref = self.reference(experiment)
        except ChaosResourceNotFoundError:
            return
        uid = ref.uid
        if ref.request_id and not uid:
            # A POST response was lost. Prove ownership before issuing any DELETE.
            try:
                current = self._read(ref)
            except ChaosResourceNotFoundError:
                return
            uid = current["metadata"].get("uid")
            if not uid:
                raise ChaosMeshConnectionError(f"Cannot verify UID for {ref.key}")
        options = {"uid": uid} if uid else {}
        self.client.delete_chaos_resource(
            kind=ref.kind, namespace=ref.namespace, name=ref.name, **options
        )
        logger.info("Requested deletion of %s", ref.key)

    def get_status(self, experiment: Target) -> Dict[str, Any]:
        """Read status, allowing for the interval before the controller first writes it."""
        resource = self._read(self.reference(experiment))
        return resource.get("status") or {}

    def wait_for_injection(
        self,
        experiment: Target,
        timeout: Optional[float] = None,
        poll_interval: Optional[float] = None,
        *,
        verify_effect: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Wait for AllInjected and optionally poll a bounded, read-only workload check."""
        settings = self.settings
        return self._wait(
            self.reference(experiment),
            settings.wait_timeout if timeout is None else timeout,
            settings.poll_interval if poll_interval is None else poll_interval,
            deleting=False,
            verify_effect=verify_effect,
        )

    def wait_for_deletion(
        self, experiment: Target, timeout: float = 30, poll_interval: float = 1.0
    ) -> bool:
        """Wait until the original resource has disappeared, including finalization."""
        return self._wait(self.reference(experiment), timeout, poll_interval, deleting=True)

    def _observe(self, ref: ExperimentRef, deadline: float, *, deleting: bool) -> Tuple[bool, str]:
        try:
            resource = self._read(ref, deadline)
        except ChaosResourceNotFoundError:
            return deleting, "not found"
        except ExperimentReplacedError:
            if deleting:
                return True, "replaced"
            raise
        if deleting:
            return False, "resource still present"
        if (resource.get("metadata") or {}).get("deletionTimestamp"):
            raise ExperimentFailedError(f"{ref.key} is being deleted")
        status = resource.get("status") or {}
        injected, detail = _injection_state(ref.key, status)
        if injected:
            error = injection_error(ref.kind, resource.get("spec") or {}, status)
            if error:
                raise ExperimentFailedError(f"{ref.key}: {error}")
        return injected, detail

    def _wait(
        self,
        ref: ExperimentRef,
        timeout: float,
        interval: float,
        *,
        deleting: bool,
        verify_effect: Optional[Callable[[], bool]] = None,
    ) -> bool:
        validate_seconds("timeout", timeout)
        validate_seconds("poll_interval", interval)
        deadline = time.monotonic() + timeout
        action = "deletion" if deleting else "injection"
        detail = "not observed"
        while time.monotonic() < deadline:
            complete, detail = self._observe(ref, deadline, deleting=deleting)
            if complete and verify_effect is not None and time.monotonic() < deadline:
                complete = verify_effect()
                if not isinstance(complete, bool):
                    raise TypeError("verify_effect must return a bool")
                if not complete:
                    detail = "AllInjected=True, workload effect not observed"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if complete:
                return True
            time.sleep(min(interval, remaining))

        raise ExperimentTimeoutError(
            f"{ref.key} {action} timeout after {timeout:g}s (last observation: {detail})"
        )
