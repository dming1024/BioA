"""BioA 2.0 visualization domain layer (WP0 foundation, WP2-A/WP2-B).

This package defines the minimal, versioned visualization contract
(``VisualizationSpec``) and a compatibility reader for legacy
``bioa.visual_metadata/v1`` metadata (WP0), visualization persistence and
versioning primitives (WP2-A), and the operation taxonomy, patch allowlist,
intent schema and deterministic intent parser (WP2-B).  Rendering remains in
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
from bioa.visualization.intent import (
    VISUALIZATION_INTENT_SCHEMA_VERSION,
    VisualizationIntent,
    apply_intent,
    parse_visualization_intent,
    validate_intent,
)
from bioa.visualization.operations import (
    ANALYSIS_OPERATIONS,
    COMPATIBLE_CHART_CONVERSIONS,
    EXECUTABLE_OPERATIONS,
    VisualizationControl,
    VisualizationOperation,
    allowed_patch_paths,
    apply_patch,
    is_executable_operation,
    validate_patch,
)
from bioa.visualization.validators import (
    VisualizationSpecError,
    ensure_valid_spec,
    spec_issues,
    validate_visualization_spec,
)
from bioa.visualization.data import (
    ADAPTER_VERSION,
    ChartAdapter,
    EnrichmentDotplotAdapter,
    ResultArtifactSource,
    VisualizationData,
    VolcanoAdapter,
)
from bioa.visualization.registry import (
    ChartRegistration,
    get_chart_registration,
    register_chart,
    supported_visualization_charts,
)
from bioa.visualization.service import (
    apply_visualization_intent,
    create_visualization_from_result,
    restore_visualization_version,
)
from bioa.visualization.exporters import (
    EXPORT_FORMATS,
    ExportResult,
    export_visualization,
)

__all__ = [
    "ADAPTER_VERSION",
    "ANALYSIS_OPERATIONS",
    "COMPATIBLE_CHART_CONVERSIONS",
    "EXECUTABLE_OPERATIONS",
    "EXPORT_FORMATS",
    "ExportResult",
    "LEGACY_VISUAL_METADATA_FORMAT",
    "LegacyVisualMetadata",
    "SUPPORTED_CHART_TYPES",
    "VISUALIZATION_INTENT_SCHEMA_VERSION",
    "VISUALIZATION_SPEC_SCHEMA_VERSION",
    "ChartAdapter",
    "ChartRegistration",
    "EnrichmentDotplotAdapter",
    "ReferenceLines",
    "RendererConfig",
    "ResultArtifactSource",
    "VisualizationAnnotations",
    "VisualizationChartTypeMismatchError",
    "VisualizationControl",
    "VisualizationData",
    "VisualizationDataIntegrityError",
    "VisualizationDataRef",
    "VisualizationError",
    "VisualizationFilters",
    "VisualizationIntent",
    "VisualizationNotFoundError",
    "VisualizationOperation",
    "VisualizationOwnershipError",
    "VisualizationPatchError",
    "VisualizationSpec",
    "VisualizationSpecError",
    "VisualizationStaleError",
    "VisualizationValidationError",
    "VisualizationVersionConflictError",
    "VolcanoAdapter",
    "allowed_patch_paths",
    "apply_intent",
    "apply_patch",
    "apply_visualization_intent",
    "create_visualization_from_result",
    "ensure_valid_spec",
    "export_visualization",
    "get_chart_registration",
    "is_executable_operation",
    "legacy_metadata_to_spec",
    "load_legacy_visual_metadata",
    "new_version_id",
    "new_visualization_id",
    "parse_visualization_intent",
    "register_chart",
    "restore_visualization_version",
    "spec_issues",
    "supported_visualization_charts",
    "validate_intent",
    "validate_patch",
    "validate_visualization_spec",
]
