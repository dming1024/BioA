"""Error hierarchy for visualization persistence and versioning."""

from __future__ import annotations

__all__ = [
    "VisualizationArtifactIntegrityError",
    "VisualizationChartTypeMismatchError",
    "VisualizationDataIntegrityError",
    "VisualizationError",
    "VisualizationNotFoundError",
    "VisualizationOwnershipError",
    "VisualizationPatchError",
    "VisualizationPublicationError",
    "VisualizationStaleError",
    "VisualizationValidationError",
    "VisualizationVersionConflictError",
]


class VisualizationError(RuntimeError):
    """Base error for visualization domain operations."""


class VisualizationNotFoundError(VisualizationError):
    """Raised when a visualization or visualization version is not found."""


class VisualizationValidationError(VisualizationError):
    """Raised when a visualization request or state fails validation."""


class VisualizationOwnershipError(VisualizationValidationError):
    """Raised when a project, result, or artifact ownership check fails."""


class VisualizationDataIntegrityError(VisualizationValidationError):
    """Raised when visualization data is missing, corrupt, or inconsistent."""


class VisualizationArtifactIntegrityError(VisualizationDataIntegrityError):
    """Raised when a regenerated render artifact cannot reproduce recorded bytes."""


class VisualizationPatchError(VisualizationValidationError):
    """Raised when a visualization spec patch is disallowed or invalid."""


class VisualizationStaleError(VisualizationDataIntegrityError):
    """Raised when a visualization references stale or changed source data."""


class VisualizationPublicationError(VisualizationError):
    """Raised when staged render validation or artifact publication fails."""


class VisualizationChartTypeMismatchError(VisualizationValidationError):
    """Raised when a spec chart type differs from its visualization's chart type."""


class VisualizationVersionConflictError(VisualizationError):
    """Raised when a version creation conflicts with the current visualization state."""

    def __init__(
        self,
        visualization_id: str,
        message: str,
        *,
        expected_version_number: int | None = None,
        actual_version_number: int | None = None,
        expected_parent_version_id: str | None = None,
        actual_parent_version_id: str | None = None,
    ) -> None:
        self.visualization_id = visualization_id
        self.message = message
        self.expected_version_number = expected_version_number
        self.actual_version_number = actual_version_number
        self.expected_parent_version_id = expected_parent_version_id
        self.actual_parent_version_id = actual_parent_version_id
        super().__init__(f"{message} (visualization_id={visualization_id})")
