"""Compatibility reader for legacy ``bioa.visual_metadata/v1`` sidecars.

Existing R and Python writers (``execution/plot_style.R`` and
``presentation/rerender.py``) write ``metadata.json`` / ``metadata_<skill>.json``
with this flat format.  WP0 keeps those files readable and offers conversion to
the new :class:`VisualizationSpec` given external identity/context.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from bioa.presentation.style import StyleSpec
from bioa.visualization.models import (
    VisualizationDataRef,
    VisualizationSpec,
)

LEGACY_VISUAL_METADATA_FORMAT = "bioa.visual_metadata/v1"

_LEGACY_STYLE_KEY_MAP = {
    "width": "figure_width",
    "height": "figure_height",
}


class LegacyVisualMetadata(BaseModel):
    """Parsed legacy ``bioa.visual_metadata/v1`` payload."""

    model_config = ConfigDict(extra="allow")

    format: str = LEGACY_VISUAL_METADATA_FORMAT
    style: dict[str, Any] = Field(default_factory=dict)
    figures: list[dict[str, Any]] = Field(default_factory=list)
    highlight_genes: list[str] = Field(default_factory=list)
    analysis_summary: dict[str, Any] | None = None

    @field_validator("format")
    @classmethod
    def _format(cls, value: str) -> str:
        if value != LEGACY_VISUAL_METADATA_FORMAT:
            raise ValueError(
                f"legacy visual metadata format must be "
                f"{LEGACY_VISUAL_METADATA_FORMAT!r}, got {value!r}"
            )
        return value

    @field_validator("highlight_genes", mode="before")
    @classmethod
    def _highlights(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [tok.strip() for tok in value.split(",") if tok.strip()]
        if isinstance(value, (list, tuple)):
            return [str(v).strip() for v in value if str(v).strip()]
        return []


def load_legacy_visual_metadata(
    source: str | Path | dict[str, Any],
) -> LegacyVisualMetadata:
    """Load a legacy metadata dict or JSON file into a validated model."""
    data: Any = source
    if isinstance(source, (str, Path)):
        path = Path(source)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ValueError(f"cannot read legacy visual metadata {path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"invalid JSON in legacy visual metadata {path}: {exc}"
            ) from exc
    if not isinstance(data, dict):
        raise ValueError("legacy visual metadata must be a JSON object")
    return LegacyVisualMetadata.model_validate(data)


def legacy_style_to_spec_style(style: dict[str, Any] | None) -> StyleSpec:
    """Map legacy flat style keys (width/height) onto StyleSpec fields."""
    mapped: dict[str, Any] = {}
    for key, value in (style or {}).items():
        if value is None:
            continue
        target = _LEGACY_STYLE_KEY_MAP.get(key, key)
        if target in StyleSpec.model_fields:
            mapped[target] = value
    return StyleSpec(**mapped)


def legacy_metadata_to_spec(
    metadata: LegacyVisualMetadata | dict[str, Any],
    *,
    analysis_result_id: str,
    chart_type: str,
    data_ref: VisualizationDataRef | dict[str, Any],
    visualization_id: str | None = None,
    encoding: dict[str, str] | None = None,
    annotations: dict[str, Any] | None = None,
) -> VisualizationSpec:
    """Convert legacy metadata into a VisualizationSpec using explicit context.

    Legacy metadata lacks analysis-result/chart identity, so callers must
    provide ``analysis_result_id``, ``chart_type`` and ``data_ref``.
    """
    meta = (
        metadata
        if isinstance(metadata, LegacyVisualMetadata)
        else LegacyVisualMetadata.model_validate(metadata)
    )
    style = legacy_style_to_spec_style(meta.style)
    if meta.highlight_genes and not style.highlight_genes:
        style.highlight_genes = list(meta.highlight_genes)
    payload: dict[str, Any] = {
        "analysis_result_id": analysis_result_id,
        "chart_type": chart_type,
        "data_ref": data_ref,
        "style": style,
        "encoding": dict(encoding or {}),
        "annotations": dict(annotations or {}),
    }
    if visualization_id:
        payload["visualization_id"] = visualization_id
    return VisualizationSpec.model_validate(payload)
