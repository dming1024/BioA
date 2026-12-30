"""BioA 2.0 visualization domain foundation (WP0).

This package defines the minimal, versioned visualization contract
(``VisualizationSpec``) and a compatibility reader for legacy
``bioa.visual_metadata/v1`` metadata.  Rendering remains in
``bioa.presentation``; no second renderer or style system is introduced here.
"""

from bioa.visualization.errors import (
    VisualizationChartTypeMismatchError,
    VisualizationDataIntegrityError,
    VisualizationError,
    VisualizationNotFoundError,
    VisualizationOwnershipError,
    VisualizationPatchError,
    VisualizationStaleError,
    VisualizationValidationError,
    VisualizationVersionConflictError,
)
from bioa.visualization.legacy import (
    LEGACY_VISUAL_METADATA_FORMAT,
    LegacyVisualMetadata,
    legacy_metadata_to_spec,
    load_legacy_visual_metadata,
)
from bioa.visualization.models import (
    SUPPORTED_CHART_TYPES,
    VISUALIZATION_SPEC_SCHEMA_VERSION,
    ReferenceLines,
    RendererConfig,
    VisualizationAnnotations,
    VisualizationDataRef,
    VisualizationFilters,
    VisualizationSpec,
    new_version_id,
    new_visualization_id,
)
from bioa.visualization.validators import (
    VisualizationSpecError,
    ensure_valid_spec,
    spec_issues,
    validate_visualization_spec,
)

__all__ = [
    "LEGACY_VISUAL_METADATA_FORMAT",
    "LegacyVisualMetadata",
    "SUPPORTED_CHART_TYPES",
    "VISUALIZATION_SPEC_SCHEMA_VERSION",
    "ReferenceLines",
    "RendererConfig",
    "VisualizationAnnotations",
    "VisualizationChartTypeMismatchError",
    "VisualizationDataIntegrityError",
    "VisualizationDataRef",
    "VisualizationError",
    "VisualizationFilters",
    "VisualizationNotFoundError",
    "VisualizationOwnershipError",
    "VisualizationPatchError",
    "VisualizationSpec",
    "VisualizationSpecError",
    "VisualizationStaleError",
    "VisualizationValidationError",
    "VisualizationVersionConflictError",
    "ensure_valid_spec",
    "legacy_metadata_to_spec",
    "load_legacy_visual_metadata",
    "new_version_id",
    "new_visualization_id",
    "spec_issues",
    "validate_visualization_spec",
]
