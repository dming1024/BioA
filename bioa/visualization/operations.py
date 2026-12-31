"""Visualization operation taxonomy and patch allowlist (WP2-B).

This module is the single place that decides which patch paths may be applied
to a :class:`~bioa.visualization.models.VisualizationSpec` and which values are
acceptable.  Style vocabulary is reused from :mod:`bioa.presentation.style` so
no third style system is introduced.

Reference lines (``annotations.reference_lines``) and display-only filters
(``filters.display_only``) are validated and applied independently: patching
one never touches the other.
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Mapping
from enum import Enum
from typing import Any, Callable

from pydantic import ValidationError

from bioa.presentation.style import STYLE_PALETTES, STYLE_THEMES, StyleSpec
from bioa.visualization.errors import VisualizationPatchError
from bioa.visualization.models import SUPPORTED_CHART_TYPES, VisualizationSpec
from bioa.visualization.validators import VisualizationSpecError, validate_visualization_spec

__all__ = [
    "ANALYSIS_OPERATIONS",
    "COMPATIBLE_CHART_CONVERSIONS",
    "EXECUTABLE_OPERATIONS",
    "VisualizationControl",
    "VisualizationOperation",
    "allowed_patch_paths",
    "apply_patch",
    "is_executable_operation",
    "validate_patch",
]


class VisualizationOperation(str, Enum):
    STYLE_UPDATE = "STYLE_UPDATE"
    DISPLAY_FILTER = "DISPLAY_FILTER"
    PLOT_TRANSFORM = "PLOT_TRANSFORM"
    ANNOTATION_UPDATE = "ANNOTATION_UPDATE"
    CHART_TYPE_CHANGE = "CHART_TYPE_CHANGE"
    ANALYSIS_UPDATE = "ANALYSIS_UPDATE"
    NEW_ANALYSIS = "NEW_ANALYSIS"


class VisualizationControl(str, Enum):
    CREATE_VISUALIZATION = "CREATE_VISUALIZATION"
    RESTORE_VERSION = "RESTORE_VERSION"
    LIST_VERSIONS = "LIST_VERSIONS"
    EXPORT = "EXPORT"


EXECUTABLE_OPERATIONS: frozenset[VisualizationOperation] = frozenset(
    {
        VisualizationOperation.STYLE_UPDATE,
        VisualizationOperation.DISPLAY_FILTER,
        VisualizationOperation.PLOT_TRANSFORM,
        VisualizationOperation.ANNOTATION_UPDATE,
    }
)

ANALYSIS_OPERATIONS: frozenset[VisualizationOperation] = frozenset(
    {
        VisualizationOperation.ANALYSIS_UPDATE,
        VisualizationOperation.NEW_ANALYSIS,
    }
)

# MVP: no in-place chart conversions; cross-chart changes create a new visualization.
COMPATIBLE_CHART_CONVERSIONS: dict[tuple[str, str], tuple[str, ...]] = {}

# Derived from the shared StyleSpec vocabulary; highlight_genes is canonical
# under annotations.highlight_genes and is not patchable via style.*.
_STYLE_FIELDS: tuple[str, ...] = tuple(
    field for field in StyleSpec.model_fields if field != "highlight_genes"
)

_STYLE_PATCH_PATHS: frozenset[str] = frozenset(
    f"style.{field}" for field in _STYLE_FIELDS
)

_VOLCANO_FILTER_PATHS: frozenset[str] = frozenset(
    {
        "filters.display_only.max_padj",
        "filters.display_only.min_abs_logfc",
    }
)

_VOLCANO_ANNOTATION_PATHS: frozenset[str] = frozenset(
    {
        "annotations.reference_lines.padj_threshold",
        "annotations.reference_lines.logfc_threshold",
        "annotations.highlight_genes",
        "annotations.top_n_up",
        "annotations.top_n_down",
    }
)

_PCA_FILTER_PATHS: frozenset[str] = frozenset(
    {
        "filters.display_only.groups",
    }
)

_PCA_ANNOTATION_PATHS: frozenset[str] = frozenset(
    {
        "annotations.highlight_samples",
        "annotations.show_labels",
    }
)

_ENRICHMENT_FILTER_PATHS: frozenset[str] = frozenset(
    {
        "filters.display_only.max_padj",
        "filters.display_only.min_gene_count",
        "filters.display_only.top_n",
    }
)

_ENRICHMENT_ANNOTATION_PATHS: frozenset[str] = frozenset(
    {
        "annotations.highlight_terms",
    }
)

_CHART_SPECIFIC_PATHS: dict[str, frozenset[str]] = {
    "volcano": _VOLCANO_FILTER_PATHS | _VOLCANO_ANNOTATION_PATHS,
    "pca": _PCA_FILTER_PATHS | _PCA_ANNOTATION_PATHS,
    "enrichment_dotplot": (
        _ENRICHMENT_FILTER_PATHS | _ENRICHMENT_ANNOTATION_PATHS
    ),
}

_OPERATION_PREFIXES: dict[VisualizationOperation, tuple[str, ...]] = {
    VisualizationOperation.STYLE_UPDATE: ("style.",),
    VisualizationOperation.DISPLAY_FILTER: ("filters.display_only.",),
    VisualizationOperation.ANNOTATION_UPDATE: ("annotations.",),
    VisualizationOperation.PLOT_TRANSFORM: ("transforms.",),
}

_FORBIDDEN_EXACT: frozenset[str] = frozenset(
    {"analysis_result_id", "data_ref", "chart_type", "parameters"}
)
_FORBIDDEN_PREFIXES: tuple[str, ...] = (
    "analysis_result_id.",
    "data_ref.",
    "chart_type.",
    "parameters.",
)

_FONT_FAMILIES: frozenset[str] = frozenset({"sans", "serif"})
_BACKGROUNDS: frozenset[str] = frozenset({"white", "transparent", "dark"})
_ALLOWED_COLOR_NAMES: frozenset[str] = frozenset(
    {
        "red",
        "blue",
        "gray",
        "grey",
        "green",
        "orange",
        "purple",
        "yellow",
        "black",
        "white",
    }
)
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _is_forbidden_path(path: str) -> bool:
    return path in _FORBIDDEN_EXACT or path.startswith(_FORBIDDEN_PREFIXES)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _validate_theme(value: Any) -> str:
    if not isinstance(value, str) or value not in STYLE_THEMES:
        raise ValueError(f"must be one of {STYLE_THEMES}")
    return value


def _validate_palette(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in STYLE_PALETTES:
        raise ValueError(f"must be null or one of {STYLE_PALETTES}")
    return value


def _validate_font_family(value: Any) -> str:
    if not isinstance(value, str) or value not in _FONT_FAMILIES:
        raise ValueError(f"must be one of {sorted(_FONT_FAMILIES)}")
    return value


def _validate_background(value: Any) -> str:
    if not isinstance(value, str) or value not in _BACKGROUNDS:
        raise ValueError(f"must be one of {sorted(_BACKGROUNDS)}")
    return value


def _validate_bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError("must be a boolean")
    return value


def _validate_color(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("must be a color string")
    if _HEX_COLOR_RE.fullmatch(value) or value.lower() in _ALLOWED_COLOR_NAMES:
        return value
    raise ValueError(
        "must be a hex color (#RGB or #RRGGBB) or an allowed color name"
    )


def _validate_title(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("must be a non-empty string")
    return value


def _validate_highlight_genes(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("must be a list of non-empty strings")
    out: list[str] = []
    seen: set[str] = set()
    for token in value:
        if not isinstance(token, str):
            raise ValueError("entries must be strings")
        gene = token.strip()
        if not gene:
            raise ValueError("entries must be non-empty")
        if gene not in seen:
            seen.add(gene)
            out.append(gene)
    return out


def _validate_string_list(
    value: Any,
    *,
    allow_empty: bool,
) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("must be a list of non-empty strings")
    out: list[str] = []
    seen: set[str] = set()
    for token in value:
        if not isinstance(token, str):
            raise ValueError("entries must be strings")
        cleaned = token.strip()
        if not cleaned:
            raise ValueError("entries must be non-empty")
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    if not out and not allow_empty:
        raise ValueError("must contain at least one entry")
    return out


def _validate_groups(value: Any) -> list[str]:
    return _validate_string_list(value, allow_empty=False)


def _validate_highlight_samples(value: Any) -> list[str]:
    return _validate_string_list(value, allow_empty=True)


def _validate_highlight_terms(value: Any) -> list[str]:
    return _validate_string_list(value, allow_empty=True)


def _int_validator(minimum: int | None = None, maximum: int | None = None) -> Callable[[Any], int]:
    def validate(value: Any) -> int:
        if not _is_int(value):
            raise ValueError("must be an integer")
        if minimum is not None and value < minimum:
            raise ValueError(f"must be >= {minimum}")
        if maximum is not None and value > maximum:
            raise ValueError(f"must be <= {maximum}")
        return value

    return validate


def _number_validator(
    minimum: float | None = None,
    maximum: float | None = None,
    *,
    allow_none: bool = False,
) -> Callable[[Any], Any]:
    def validate(value: Any) -> Any:
        if value is None and allow_none:
            return None
        if not _is_finite_number(value):
            raise ValueError("must be a finite number")
        if minimum is not None and value < minimum:
            raise ValueError(f"must be >= {minimum}")
        if maximum is not None and value > maximum:
            raise ValueError(f"must be <= {maximum}")
        return value

    return validate


_PATH_VALIDATORS: dict[str, Callable[[Any], Any]] = {
    "style.theme": _validate_theme,
    "style.palette": _validate_palette,
    "style.font_family": _validate_font_family,
    "style.font_size": _int_validator(6, 200),
    "style.figure_width": _number_validator(1, 50),
    "style.figure_height": _number_validator(1, 50),
    "style.dpi": _int_validator(50, 1200),
    "style.background": _validate_background,
    "style.show_grid": _validate_bool,
    "style.label_size": _number_validator(0.5, 20),
    "style.label_rotation": _validate_bool,
    "style.label_size_pt": _number_validator(0.5, 50, allow_none=True),
    "style.up_color": _validate_color,
    "style.down_color": _validate_color,
    "style.neutral_color": _validate_color,
    "style.title": _validate_title,
    "filters.display_only.max_padj": _number_validator(0, 1),
    "filters.display_only.min_abs_logfc": _number_validator(0, None),
    "filters.display_only.min_gene_count": _int_validator(0, None),
    "filters.display_only.top_n": _int_validator(1, None),
    "annotations.reference_lines.padj_threshold": _number_validator(0, 1),
    "annotations.reference_lines.logfc_threshold": _number_validator(0, None),
    "annotations.highlight_genes": _validate_highlight_genes,
    "annotations.top_n_up": _int_validator(0, None),
    "annotations.top_n_down": _int_validator(0, None),
    "filters.display_only.groups": _validate_groups,
    "annotations.highlight_samples": _validate_highlight_samples,
    "annotations.highlight_terms": _validate_highlight_terms,
    "annotations.show_labels": _validate_bool,
}


def _validate_chart_type(chart_type: Any) -> str:
    if not isinstance(chart_type, str) or chart_type not in SUPPORTED_CHART_TYPES:
        raise VisualizationPatchError(
            f"unsupported chart_type {chart_type!r}; must be one of {SUPPORTED_CHART_TYPES}"
        )
    return chart_type


def allowed_patch_paths(chart_type: str) -> set[str]:
    """Return the patch paths allowed for ``chart_type``."""
    chart = _validate_chart_type(chart_type)
    paths = set(_STYLE_PATCH_PATHS)
    paths.update(_CHART_SPECIFIC_PATHS.get(chart, frozenset()))
    return paths


def _coerce_operation(operation: Any) -> VisualizationOperation:
    if isinstance(operation, VisualizationOperation):
        return operation
    if isinstance(operation, str):
        try:
            return VisualizationOperation(operation)
        except ValueError as exc:
            raise VisualizationPatchError(
                f"unknown visualization operation {operation!r}"
            ) from exc
    raise VisualizationPatchError(
        "operation must be a VisualizationOperation or string, "
        f"got {type(operation).__name__}"
    )


def is_executable_operation(
    operation: VisualizationOperation | str,
    *,
    chart_type: str | None = None,
) -> bool:
    """Return whether ``operation`` may be applied in place for ``chart_type``."""
    try:
        op = _coerce_operation(operation)
    except VisualizationPatchError:
        return False
    if (
        not isinstance(chart_type, str)
        or chart_type not in SUPPORTED_CHART_TYPES
    ):
        return False
    if op in EXECUTABLE_OPERATIONS:
        return True
    if op is VisualizationOperation.CHART_TYPE_CHANGE:
        return any(
            source == chart_type for source, _target in COMPATIBLE_CHART_CONVERSIONS
        )
    return False


def validate_patch(
    operation: VisualizationOperation | str,
    *,
    chart_type: str,
    patch: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate and normalize ``patch`` for ``operation`` on ``chart_type``.

    Returns a deep-copied, normalized patch dict.  The caller's mapping is
    never mutated.  Raises :class:`VisualizationPatchError` on any disallowed
    path, operation mismatch, unsupported operation/chart type, or bad value.
    """
    op = _coerce_operation(operation)
    if op not in EXECUTABLE_OPERATIONS:
        raise VisualizationPatchError(
            f"operation {op.value} cannot be applied as an in-place patch"
        )
    chart = _validate_chart_type(chart_type)
    if not isinstance(patch, Mapping):
        raise VisualizationPatchError(
            f"patch must be a mapping, got {type(patch).__name__}"
        )
    if not patch:
        raise VisualizationPatchError("patch must not be empty")

    allowed = allowed_patch_paths(chart)
    prefixes = _OPERATION_PREFIXES[op]
    normalized: dict[str, Any] = {}
    for path, value in patch.items():
        if not isinstance(path, str) or not path:
            raise VisualizationPatchError(
                f"patch keys must be non-empty strings, got {path!r}"
            )
        if _is_forbidden_path(path):
            raise VisualizationPatchError(f"patch path {path!r} is forbidden")
        if not path.startswith(prefixes):
            raise VisualizationPatchError(
                f"patch path {path!r} does not match operation {op.value}"
            )
        if path not in allowed:
            raise VisualizationPatchError(
                f"patch path {path!r} is not allowed for chart_type {chart!r}"
            )
        validator = _PATH_VALIDATORS.get(path)
        if validator is None:
            raise VisualizationPatchError(
                f"patch path {path!r} has no registered value validator"
            )
        try:
            normalized[path] = validator(value)
        except ValueError as exc:
            raise VisualizationPatchError(
                f"invalid value for patch path {path!r}: {exc}"
            ) from exc
    return copy.deepcopy(normalized)


def _infer_operation(patch: Any) -> VisualizationOperation:
    if not isinstance(patch, Mapping):
        raise VisualizationPatchError(
            f"patch must be a mapping, got {type(patch).__name__}"
        )
    if not patch:
        raise VisualizationPatchError("patch must not be empty")

    operations: set[VisualizationOperation] = set()
    for path in patch:
        if not isinstance(path, str) or not path:
            raise VisualizationPatchError(
                f"patch keys must be non-empty strings, got {path!r}"
            )
        if _is_forbidden_path(path):
            raise VisualizationPatchError(f"patch path {path!r} is forbidden")
        if path.startswith("style."):
            operations.add(VisualizationOperation.STYLE_UPDATE)
        elif path.startswith("filters.display_only."):
            operations.add(VisualizationOperation.DISPLAY_FILTER)
        elif path.startswith("annotations."):
            operations.add(VisualizationOperation.ANNOTATION_UPDATE)
        elif path == "transforms" or path.startswith("transforms."):
            operations.add(VisualizationOperation.PLOT_TRANSFORM)
        else:
            raise VisualizationPatchError(
                f"cannot infer operation for patch path {path!r}"
            )
    if len(operations) != 1:
        raise VisualizationPatchError(
            "patch mixes multiple operation prefixes: "
            + ", ".join(sorted(op.value for op in operations))
        )
    return next(iter(operations))


def _set_dotted(target: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    node = target
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def apply_patch(
    spec: VisualizationSpec,
    patch: Mapping[str, Any],
    *,
    operation: VisualizationOperation | str | None = None,
) -> VisualizationSpec:
    """Apply a validated patch to ``spec`` and return a new valid spec.

    The original spec is never modified.  ``annotations.reference_lines.*``
    and ``filters.display_only.*`` are nested independently.  Validation
    failures raise :class:`VisualizationPatchError`.
    """
    if not isinstance(spec, VisualizationSpec):
        raise VisualizationPatchError(
            f"spec must be a VisualizationSpec, got {type(spec).__name__}"
        )
    if operation is None:
        operation = _infer_operation(patch)
    normalized = validate_patch(
        operation, chart_type=spec.chart_type, patch=patch
    )

    data = copy.deepcopy(spec.model_dump(mode="json"))
    for path, value in normalized.items():
        _set_dotted(data, path, value)

    try:
        candidate = VisualizationSpec.model_validate(data)
        return validate_visualization_spec(candidate)
    except (ValidationError, VisualizationSpecError) as exc:
        raise VisualizationPatchError(
            f"patched spec failed validation: {exc}"
        ) from exc
