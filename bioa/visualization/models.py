"""Versioned visualization domain models (ADR-002, WP0 foundation).

Style fields reuse :class:`bioa.presentation.style.StyleSpec` to avoid a second
style vocabulary.  This module deliberately contains no rendering logic and no
persistence service; those belong to later work packages.
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from bioa.presentation.style import StyleSpec

VISUALIZATION_SPEC_SCHEMA_VERSION = "bioa.visualization_spec/v1"

SUPPORTED_CHART_TYPES: tuple[str, ...] = (
    "volcano",
    "pca",
    "enrichment_dotplot",
    "enrichment_plot",
    "heatmap",
    "ma_plot",
    "boxplot",
    "deg_bar",
    "gsea_plot",
    "survival_plot",
    "roc_plot",
    "network_plot",
)

SUPPORTED_RENDERERS: tuple[str, ...] = ("ggplot2", "svg", "plotly")


def new_visualization_id() -> str:
    return f"viz-{uuid.uuid4().hex[:12]}"


def new_version_id() -> str:
    return f"vviz-{uuid.uuid4().hex[:12]}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class VisualizationDataRef(BaseModel):
    """Reference to the AnalysisResult artifact backing a visualization."""

    model_config = ConfigDict(extra="forbid")

    artifact_id: str
    content_hash: str | None = None
    name: str | None = None

    @field_validator("artifact_id")
    @classmethod
    def _artifact_id(cls, value: str) -> str:
        value = str(value or "").strip()
        if not value:
            raise ValueError("data_ref.artifact_id must not be empty")
        return value


class VisualizationFilters(BaseModel):
    """Display-only filters; never scientific selection parameters."""

    model_config = ConfigDict(extra="forbid")

    display_only: dict[str, Any] = Field(default_factory=dict)

    @field_validator("display_only")
    @classmethod
    def _display_only_keys(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError("filters.display_only must be an object")
        for key in value:
            if not isinstance(key, str) or not key.strip():
                raise ValueError("filters.display_only keys must be non-empty strings")
        return value


class ReferenceLines(BaseModel):
    """Visual threshold guide lines; never hides points or changes results."""

    model_config = ConfigDict(extra="forbid")

    padj_threshold: float | None = None
    logfc_threshold: float | None = None

    @field_validator("padj_threshold", "logfc_threshold", mode="before")
    @classmethod
    def _number_or_none(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("reference line thresholds must be numeric or None")
        try:
            number = float(value)
        except OverflowError as exc:
            raise ValueError(
                "reference line thresholds must be finite numbers"
            ) from exc
        if not math.isfinite(number):
            raise ValueError("reference line thresholds must be finite numbers")
        return number

    @field_validator("padj_threshold")
    @classmethod
    def _padj_range(cls, value: float | None) -> float | None:
        if value is not None and not (0.0 <= value <= 1.0):
            raise ValueError("reference_lines.padj_threshold must be within [0, 1]")
        return value

    @field_validator("logfc_threshold")
    @classmethod
    def _logfc_range(cls, value: float | None) -> float | None:
        if value is not None and not (value >= 0.0):
            raise ValueError("reference_lines.logfc_threshold must be >= 0")
        return value


class VisualizationAnnotations(BaseModel):
    """Structured annotations for a visualization spec."""

    model_config = ConfigDict(extra="forbid")

    highlight_genes: list[str] = Field(default_factory=list)
    highlight_samples: list[str] = Field(default_factory=list)
    highlight_terms: list[str] = Field(default_factory=list)
    show_labels: bool | None = None
    top_n_up: int | None = None
    top_n_down: int | None = None
    reference_lines: ReferenceLines | None = None

    @field_validator("highlight_genes", mode="before")
    @classmethod
    def _highlight_genes(cls, value: Any) -> list[str]:
        if not isinstance(value, (list, tuple)):
            raise ValueError("highlight_genes must be a list of non-empty strings")
        out: list[str] = []
        seen: set[str] = set()
        for token in value:
            if not isinstance(token, str):
                raise ValueError("highlight_genes entries must be strings")
            gene = token.strip()
            if not gene:
                raise ValueError("highlight_genes entries must be non-empty")
            if gene not in seen:
                seen.add(gene)
                out.append(gene)
        return out

    @field_validator("highlight_samples", mode="before")
    @classmethod
    def _highlight_samples(cls, value: Any) -> list[str]:
        if not isinstance(value, (list, tuple)):
            raise ValueError(
                "highlight_samples must be a list of non-empty strings"
            )
        out: list[str] = []
        seen: set[str] = set()
        for token in value:
            if not isinstance(token, str):
                raise ValueError("highlight_samples entries must be strings")
            sample = token.strip()
            if not sample:
                raise ValueError("highlight_samples entries must be non-empty")
            if sample not in seen:
                seen.add(sample)
                out.append(sample)
        return out

    @field_validator("highlight_terms", mode="before")
    @classmethod
    def _highlight_terms(cls, value: Any) -> list[str]:
        if not isinstance(value, (list, tuple)):
            raise ValueError(
                "highlight_terms must be a list of non-empty strings"
            )
        out: list[str] = []
        seen: set[str] = set()
        for token in value:
            if not isinstance(token, str):
                raise ValueError("highlight_terms entries must be strings")
            term = token.strip()
            if not term:
                raise ValueError("highlight_terms entries must be non-empty")
            if term not in seen:
                seen.add(term)
                out.append(term)
        return out

    @field_validator("show_labels", mode="before")
    @classmethod
    def _show_labels(cls, value: Any) -> Any:
        if value is None:
            return None
        if not isinstance(value, bool):
            raise ValueError("show_labels must be a boolean or None")
        return value

    @field_validator("top_n_up", "top_n_down", mode="before")
    @classmethod
    def _top_n(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("top_n values must be integers or None")
        if value < 0:
            raise ValueError("top_n values must be >= 0")
        return value


class RendererConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preferred: str = "ggplot2"
    interactive: bool = False

    @field_validator("preferred")
    @classmethod
    def _preferred(cls, value: str) -> str:
        value = str(value or "").strip().lower()
        if value not in SUPPORTED_RENDERERS:
            raise ValueError(
                f"renderer.preferred must be one of {SUPPORTED_RENDERERS}"
            )
        return value


class VisualizationSpec(BaseModel):
    """Declarative, versioned chart intent/state (minimal WP0 contract)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: str = VISUALIZATION_SPEC_SCHEMA_VERSION
    visualization_id: str = Field(default_factory=new_visualization_id)
    analysis_result_id: str
    chart_type: str
    data_ref: VisualizationDataRef
    encoding: dict[str, str] = Field(default_factory=dict)
    filters: VisualizationFilters = Field(default_factory=VisualizationFilters)
    transforms: list[dict[str, Any]] = Field(default_factory=list)
    style: StyleSpec = Field(default_factory=StyleSpec)
    annotations: dict[str, Any] = Field(default_factory=dict)
    renderer: RendererConfig = Field(default_factory=RendererConfig)
    created_at: str = Field(default_factory=_now)

    @field_validator("schema_version")
    @classmethod
    def _schema_version(cls, value: str) -> str:
        if value != VISUALIZATION_SPEC_SCHEMA_VERSION:
            raise ValueError(
                f"schema_version must be {VISUALIZATION_SPEC_SCHEMA_VERSION!r}"
            )
        return value

    @field_validator("visualization_id")
    @classmethod
    def _visualization_id(cls, value: str) -> str:
        value = str(value or "").strip()
        if not value:
            raise ValueError("visualization_id must not be empty")
        return value

    @field_validator("analysis_result_id")
    @classmethod
    def _analysis_result_id(cls, value: str) -> str:
        value = str(value or "").strip()
        if not value:
            raise ValueError("analysis_result_id must not be empty")
        return value

    @field_validator("chart_type")
    @classmethod
    def _chart_type(cls, value: str) -> str:
        value = str(value or "").strip()
        if value not in SUPPORTED_CHART_TYPES:
            raise ValueError(
                f"chart_type must be one of {SUPPORTED_CHART_TYPES}"
            )
        return value

    @field_validator("encoding")
    @classmethod
    def _encoding(cls, value: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for key, field_name in (value or {}).items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("encoding keys must be non-empty strings")
            if not isinstance(field_name, str) or not field_name.strip():
                raise ValueError("encoding values must be non-empty strings")
            out[key] = field_name
        return out

    @field_validator("transforms")
    @classmethod
    def _transforms(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if value is None:
            return []
        for item in value:
            if not isinstance(item, dict):
                raise ValueError("transforms entries must be objects")
        return list(value)
