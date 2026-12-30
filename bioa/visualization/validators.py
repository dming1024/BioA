"""Validation interfaces for VisualizationSpec (WP0 foundation)."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from bioa.visualization.models import (
    SUPPORTED_CHART_TYPES,
    VISUALIZATION_SPEC_SCHEMA_VERSION,
    VisualizationSpec,
)


class VisualizationSpecError(ValueError):
    """Raised when a VisualizationSpec payload fails validation."""


def validate_visualization_spec(
    payload: VisualizationSpec | dict[str, Any],
) -> VisualizationSpec:
    """Validate a spec object or dict and return a typed VisualizationSpec."""
    if isinstance(payload, VisualizationSpec):
        spec = payload
    elif isinstance(payload, dict):
        try:
            spec = VisualizationSpec.model_validate(payload)
        except ValidationError as exc:
            raise VisualizationSpecError(
                f"invalid VisualizationSpec: {exc}"
            ) from exc
    else:
        raise VisualizationSpecError(
            f"VisualizationSpec must be a model or object, got {type(payload).__name__}"
        )
    issues = spec_issues(spec)
    if issues:
        raise VisualizationSpecError("invalid VisualizationSpec: " + "; ".join(issues))
    return spec


def spec_issues(spec: VisualizationSpec) -> list[str]:
    """Return semantic validation issues for a parsed spec (empty if valid)."""
    issues: list[str] = []
    if spec.schema_version != VISUALIZATION_SPEC_SCHEMA_VERSION:
        issues.append(
            f"unsupported schema_version {spec.schema_version!r}; "
            f"expected {VISUALIZATION_SPEC_SCHEMA_VERSION!r}"
        )
    if spec.chart_type not in SUPPORTED_CHART_TYPES:
        issues.append(f"unsupported chart_type {spec.chart_type!r}")
    if not spec.analysis_result_id.strip():
        issues.append("analysis_result_id is required")
    if not spec.data_ref.artifact_id.strip():
        issues.append("data_ref.artifact_id is required")
    for key, value in spec.filters.display_only.items():
        if key in ("min_abs_logfc", "max_padj") and not isinstance(value, (int, float)):
            issues.append(f"filters.display_only.{key} must be numeric")
        elif key == "max_padj" and isinstance(value, (int, float)):
            if not (0.0 <= float(value) <= 1.0):
                issues.append("filters.display_only.max_padj must be within [0, 1]")
        elif key == "min_abs_logfc" and isinstance(value, (int, float)):
            if float(value) < 0.0:
                issues.append("filters.display_only.min_abs_logfc must be >= 0")
    return issues


def ensure_valid_spec(spec: VisualizationSpec) -> VisualizationSpec:
    """Return ``spec`` if valid, else raise :class:`VisualizationSpecError`."""
    issues = spec_issues(spec)
    if issues:
        raise VisualizationSpecError("invalid VisualizationSpec: " + "; ".join(issues))
    return spec
