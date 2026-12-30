"""Custom exception hierarchy for Chaos Mesh SDK."""

from typing import Dict


class ChaosMeshSDKError(Exception):
    """Base exception for all Chaos Mesh SDK errors."""


class ChaosMeshConnectionError(ChaosMeshSDKError):
    """Kubernetes configuration, transport, or API failure."""


class ExperimentCreateUncertainError(ChaosMeshConnectionError):
    """A named create may have succeeded but its ownership could not be verified."""

    def __init__(self, message: str, request_id: str) -> None:
        self.request_id = request_id
        super().__init__(message)


class ExperimentAlreadyExistsError(ChaosMeshSDKError):
    """Another experiment already has the requested name."""


class ChaosResourceNotFoundError(ChaosMeshSDKError):
    """The requested experiment does not exist."""


class ExperimentReplacedError(ChaosMeshSDKError):
    """A different resource now occupies the original name."""


class AmbiguousSelectorError(ChaosMeshSDKError):
    """Selector configuration is ambiguous or conflicting."""


class ExperimentTimeoutError(ChaosMeshSDKError):
    """The experiment did not reach the requested state in time."""


class ExperimentFailedError(ExperimentTimeoutError):
    """Experiment reached a terminal state before injection was confirmed."""


class CleanupError(ChaosMeshSDKError):
    """One or more tracked experiments could not be removed or verified."""

    def __init__(self, failures: Dict[str, Exception]) -> None:
        self.failures = failures
        super().__init__("Cleanup failed for " + ", ".join(failures))


class ValidationError(ChaosMeshSDKError):
    """SDK input validation failed."""
