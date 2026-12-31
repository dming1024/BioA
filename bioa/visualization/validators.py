"""Validation interfaces for VisualizationSpec (WP0 foundation)."""

from __future__ import annotations

import math
import re
from typing import Any

from pydantic import ValidationError

from bioa.visualization.errors import VisualizationDataIntegrityError
from bioa.visualization.models import (
    SUPPORTED_CHART_TYPES,
    VISUALIZATION_SPEC_SCHEMA_VERSION,
    VisualizationAnnotations,
    VisualizationSpec,
)

_SHA256_PREFIX = "sha256:"
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def normalize_sha256(value: str | None) -> str | None:
    """Normalize a SHA-256 digest to lowercase ``sha256:<hex>``.

    ``None`` and ``""`` mean "absent" and return ``None``.  Bare 64-character
    hex digests and ``sha256:``-prefixed digests are accepted.  Any other
    non-empty value raises :class:`VisualizationDataIntegrityError`.
    """
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise VisualizationDataIntegrityError(
            f"sha256 digest must be a string or None, got {type(value).__name__}"
        )
    digest = value
    if digest[: len(_SHA256_PREFIX)].lower() == _SHA256_PREFIX:
        digest = digest[len(_SHA256_PREFIX) :]
    elif ":" in digest:
        raise VisualizationDataIntegrityError(f"malformed sha256 digest: {value!r}")
    if not _SHA256_HEX_RE.fullmatch(digest):
        raise VisualizationDataIntegrityError(f"malformed sha256 digest: {value!r}")
    return _SHA256_PREFIX + digest.lower()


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
    try:
        VisualizationAnnotations.model_validate(spec.annotations or {})
    except ValidationError as exc:
        issues.append(f"invalid annotations: {exc}")
    if "groups" in spec.filters.display_only:
        groups = spec.filters.display_only["groups"]
        if not isinstance(groups, list):
            issues.append(
                "filters.display_only.groups must be a list of non-empty strings"
            )
        elif not groups:
            issues.append(
                "filters.display_only.groups must contain at least one group"
            )
        else:
            for item in groups:
                if not isinstance(item, str):
                    issues.append(
                        "filters.display_only.groups entries must be strings"
                    )
                    break
                if not item.strip():
                    issues.append(
                        "filters.display_only.groups entries must be non-empty"
                    )
                    break
    for key, value in spec.filters.display_only.items():
        if key in ("min_gene_count", "top_n"):
            if isinstance(value, bool) or not isinstance(value, int):
                issues.append(
                    f"filters.display_only.{key} must be an integer"
                )
            elif key == "min_gene_count" and value < 0:
                issues.append(
                    "filters.display_only.min_gene_count must be >= 0"
                )
            elif key == "top_n" and value < 1:
                issues.append("filters.display_only.top_n must be >= 1")
            continue
        if key not in ("min_abs_logfc", "max_padj"):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            issues.append(f"filters.display_only.{key} must be numeric")
            continue
        try:
            number = float(value)
        except OverflowError:
            issues.append(
                f"filters.display_only.{key} must be a finite number"
            )
            continue
        if not math.isfinite(number):
            issues.append(f"filters.display_only.{key} must be a finite number")
        elif key == "max_padj" and not (0.0 <= number <= 1.0):
            issues.append("filters.display_only.max_padj must be within [0, 1]")
        elif key == "min_abs_logfc" and number < 0.0:
            issues.append("filters.display_only.min_abs_logfc must be >= 0")
    return issues


def ensure_valid_spec(spec: VisualizationSpec) -> VisualizationSpec:
    """Return ``spec`` if valid, else raise :class:`VisualizationSpecError`."""
    issues = spec_issues(spec)
    if issues:
        raise VisualizationSpecError("invalid VisualizationSpec: " + "; ".join(issues))
    return spec
