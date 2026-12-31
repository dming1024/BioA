"""Unified result & artifact layer (Roadmap Phase 4)."""

from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import (
    AnalysisResult,
    ArtifactRecord,
    ArtifactType,
    ResultImmutabilityError,
    ResultStatus,
    new_result_id,
)
from bioa.results.provenance import build_provenance

__all__ = [
    "AnalysisResult",
    "ArtifactRecord",
    "ArtifactStore",
    "ArtifactType",
    "ResultImmutabilityError",
    "ResultStatus",
    "build_provenance",
    "new_result_id",
]
