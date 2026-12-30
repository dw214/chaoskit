"""Context-managed experiments with retryable cleanup and guarded rollback."""

import logging
from threading import RLock
from types import TracebackType
from typing import Callable, Dict, List, Literal, Optional, Type

from chaos_sdk.client import ChaosClient
from chaos_sdk.config import ChaosSettings, validate_seconds
from chaos_sdk.exceptions import (
    CleanupError,
    ExperimentCreateUncertainError,
    ExperimentReplacedError,
)
from chaos_sdk.manager import ChaosManager, ExperimentRef
from chaos_sdk.models.base import BaseChaos

logger = logging.getLogger(__name__)


class ChaosController:
    """Own experiments for one scope. Independent scopes can run in parallel."""

    def __init__(
        self,
        client: Optional[ChaosClient] = None,
        *,
        kubeconfig_path: Optional[str] = None,
        settings: Optional[ChaosSettings] = None,
    ) -> None:
        self.manager = ChaosManager(client, kubeconfig_path=kubeconfig_path, settings=settings)
        # A second POST can be inconclusive even if we still own the first UID.
        # Keep both identities until the API server confirms which one survived.
        self._active: Dict[ExperimentRef, BaseChaos] = {}
        self._lock = RLock()

    @property
    def active_experiments(self) -> List[BaseChaos]:
        """Snapshot of submissions that may still require cleanup."""
        with self._lock:
            return list(self._active.values())

    def __enter__(self) -> "ChaosController":
        return self

    def inject(
        self,
        chaos: BaseChaos,
        wait: bool = True,
        timeout: Optional[float] = None,
        *,
        verify_effect: Optional[Callable[[], bool]] = None,
    ) -> BaseChaos:
        """Wait for injection and an optional workload probe. Roll back failed waits."""
        if wait and timeout is not None:
            validate_seconds("timeout", timeout)
        if verify_effect is not None:
            if not wait:
                raise ValueError(
                    "verify_effect requires wait=True or a separate wait_for_injection"
                )
            if not callable(verify_effect):
                raise TypeError("verify_effect must be callable")

        with self._lock:
            try:
                ref = self.manager.apply(chaos)
            except (ExperimentCreateUncertainError, KeyboardInterrupt, SystemExit) as error:
                if isinstance(error, ExperimentCreateUncertainError) or isinstance(
                    error.__cause__, ExperimentCreateUncertainError
                ):
                    self._active[self.manager.reference(chaos)] = chaos
                raise
            self._active[ref] = chaos
            if wait:
                try:
                    self.manager.wait_for_injection(
                        ref, timeout=timeout, verify_effect=verify_effect
                    )
                except BaseException:
                    try:
                        self._remove(ref, wait_for_deletion=True)
                    except Exception:
                        logger.exception("Rollback failed for %s, retaining for cleanup", ref.key)
                    raise
        return chaos

    def remove(self, chaos: BaseChaos, wait_for_deletion: bool = True) -> None:
        """Remove only an experiment submitted by this scope. Repeated removal is safe."""
        with self._lock:
            for ref, model in reversed(list(self._active.items())):
                if model is chaos:
                    self._remove(ref, wait_for_deletion)

    def _remove(self, ref: ExperimentRef, wait_for_deletion: bool) -> None:
        try:
            self.manager.delete(ref)
            if wait_for_deletion:
                self.manager.wait_for_deletion(ref)
        except ExperimentReplacedError:
            logger.warning("Leaving replacement of %s untouched", ref.key)
        del self._active[ref]

    def cleanup_all(self) -> None:
        """Clean up in reverse order. Retain failures for a subsequent attempt."""
        with self._lock:
            failures = {}
            for ref in reversed(list(self._active)):
                try:
                    self._remove(ref, wait_for_deletion=True)
                except Exception as error:
                    failures[ref.key] = error
                    logger.exception("Cleanup failed for %s", ref.key)
            if failures:
                raise CleanupError(failures)

    def close(self) -> None:
        """Release owned connections after all tracked experiments are gone."""
        with self._lock:
            self.cleanup_all()
            self.manager.close()

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> Literal[False]:
        try:
            self.close()
        except Exception:
            if exc_type is None:
                raise
            logger.exception("Cleanup incomplete while unwinding %s", exc_type.__name__)
        return False
