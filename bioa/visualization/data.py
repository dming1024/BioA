"""Chart data adapters for BioA 2.0 visualizations (WP2-C1).

Adapters project a validated result artifact into an in-memory
:class:`VisualizationData` view.  They are strictly read-only: source files are
never modified, display filters only hide rows from the in-memory view, and
reference lines are visual thresholds that never hide points.
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Protocol

from bioa.data.table_io import read_any_table
from bioa.visualization.errors import VisualizationDataIntegrityError
from bioa.visualization.models import VisualizationSpec

ADAPTER_VERSION = "bioa.viz_adapter/v1"

DEFAULT_PADJ_THRESHOLD = 0.05
DEFAULT_LOGFC_THRESHOLD = 1.0

_GENE_ALIASES = ("gene", "gene_id", "symbol")
_LOGFC_ALIASES = ("logfc", "log2foldchange", "lfc")
_PADJ_ALIASES = ("padj", "fdr", "qvalue")
_PVALUE_ALIASES = ("pvalue", "pval")


class ResultArtifactSource(Protocol):
    """Duck-typed source matching ``service.ValidatedResultArtifact``.

    Avoids importing the service layer (and its DB dependencies) into the data
    adapter module.
    """

    result: Any
    artifact: Any
    artifact_path: Path | str
    sha256: str


@dataclass(frozen=True)
class VisualizationData:
    """Visible in-memory table view plus structured provenance metadata."""

    chart_type: str
    adapter_version: str
    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_table(self) -> tuple[list[str], list[list[str]]]:
        return list(self.header), [list(row) for row in self.rows]


class ChartAdapter(ABC):
    """Projection of a validated result artifact into visualization data."""

    chart_type: ClassVar[str]
    adapter_version: ClassVar[str] = ADAPTER_VERSION

    @abstractmethod
    def validate(
        self, source: ResultArtifactSource, spec: VisualizationSpec
    ) -> list[str]:
        """Return blocker issues (empty list when the source is usable)."""

    @abstractmethod
    def load(
        self, source: ResultArtifactSource, spec: VisualizationSpec
    ) -> VisualizationData:
        """Load the visible data view or raise on invalid source data."""


def _normalize_name(name: Any) -> str:
    return str(name or "").strip().lower().replace("_", "").replace("-", "")


def _find_column(normalized_header: list[str], aliases: tuple[str, ...]) -> int | None:
    lookup: dict[str, int] = {}
    for index, name in enumerate(normalized_header):
        lookup.setdefault(name, index)
    for alias in aliases:
        key = _normalize_name(alias)
        if key in lookup:
            return lookup[key]
    return None


def _coerce_number(value: Any) -> float | None:
    """Convert a numeric-ish value to a finite float, else ``None``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _parse_cell(value: str) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        number = float(value.strip())
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _mapping_container(result: Any, name: str) -> Mapping[str, Any] | None:
    if result is None:
        return None
    if isinstance(result, Mapping):
        container = result.get(name)
    else:
        container = getattr(result, name, None)
    return container if isinstance(container, Mapping) else None


def _spec_reference_value(spec: VisualizationSpec, field_name: str) -> float | None:
    annotations = getattr(spec, "annotations", None)
    if annotations is None:
        return None
    if isinstance(annotations, Mapping):
        reference_lines = annotations.get("reference_lines")
    else:
        reference_lines = getattr(annotations, "reference_lines", None)
    if reference_lines is None:
        return None
    if isinstance(reference_lines, Mapping):
        raw = reference_lines.get(field_name)
    else:
        raw = getattr(reference_lines, field_name, None)
    return _coerce_number(raw)


@dataclass(frozen=True)
class _InspectedTable:
    header: tuple[str, ...]
    gene_idx: int | None
    logfc_idx: int | None
    padj_idx: int | None
    pvalue_idx: int | None
    valid_rows: tuple[tuple[tuple[str, ...], float, float], ...]
    n_invalid_skipped: int
    issues: tuple[str, ...]


class VolcanoAdapter(ChartAdapter):
    """Adapter for differential-expression tables (volcano MVP)."""

    chart_type = "volcano"
    adapter_version = ADAPTER_VERSION

    def validate(
        self, source: ResultArtifactSource, spec: VisualizationSpec
    ) -> list[str]:
        return list(self._inspect(source).issues)

    def load(
        self, source: ResultArtifactSource, spec: VisualizationSpec
    ) -> VisualizationData:
        inspected = self._inspect(source)
        if inspected.issues:
            raise VisualizationDataIntegrityError(
                "volcano source data is invalid: " + "; ".join(inspected.issues)
            )
        assert inspected.gene_idx is not None
        assert inspected.logfc_idx is not None
        assert inspected.padj_idx is not None

        display_filters = self._display_filters(spec)
        max_padj = display_filters.get("max_padj")
        min_abs_logfc = display_filters.get("min_abs_logfc")

        visible_rows: list[tuple[str, ...]] = []
        for cells, logfc, padj in inspected.valid_rows:
            if max_padj is not None and padj > max_padj:
                continue
            if min_abs_logfc is not None and abs(logfc) < min_abs_logfc:
                continue
            visible_rows.append(cells)

        n_total = len(inspected.valid_rows)
        n_visible = len(visible_rows)
        reference_lines = self._reference_lines(source, spec)
        pvalue_column = (
            inspected.header[inspected.pvalue_idx]
            if inspected.pvalue_idx is not None
            else None
        )
        warnings: list[str] = []
        if inspected.pvalue_idx is None:
            warnings.append(
                "missing optional pvalue column; significance uses padj only"
            )
        metadata: dict[str, Any] = {
            "adapter_version": self.adapter_version,
            "n_total": n_total,
            "n_visible": n_visible,
            "n_filtered_out": n_total - n_visible,
            "n_invalid_skipped": inspected.n_invalid_skipped,
            "source_sha256": getattr(source, "sha256", None),
            "source_path": str(Path(source.artifact_path)),
            "display_filters": dict(display_filters),
            "reference_lines": reference_lines,
            "columns": {
                "gene": inspected.header[inspected.gene_idx],
                "logfc": inspected.header[inspected.logfc_idx],
                "padj": inspected.header[inspected.padj_idx],
                "pvalue": pvalue_column,
            },
            "pvalue_available": inspected.pvalue_idx is not None,
            "warnings": warnings,
        }
        return VisualizationData(
            chart_type=self.chart_type,
            adapter_version=self.adapter_version,
            header=inspected.header,
            rows=tuple(visible_rows),
            metadata=metadata,
        )

    def _inspect(self, source: ResultArtifactSource) -> _InspectedTable:
        artifact_path = Path(source.artifact_path)
        try:
            raw_header, raw_rows = read_any_table(artifact_path)
        except (OSError, ValueError) as exc:
            return _InspectedTable(
                header=(),
                gene_idx=None,
                logfc_idx=None,
                padj_idx=None,
                pvalue_idx=None,
                valid_rows=(),
                n_invalid_skipped=0,
                issues=(f"unable to read volcano source table: {exc}",),
            )

        header = tuple(str(cell) for cell in raw_header)
        normalized = [_normalize_name(cell) for cell in header]
        gene_idx = _find_column(normalized, _GENE_ALIASES)
        logfc_idx = _find_column(normalized, _LOGFC_ALIASES)
        padj_idx = _find_column(normalized, _PADJ_ALIASES)
        pvalue_idx = _find_column(normalized, _PVALUE_ALIASES)

        issues: list[str] = []
        if gene_idx is None:
            issues.append("missing gene column")
        if logfc_idx is None:
            issues.append("missing logFC column")
        if padj_idx is None:
            issues.append("missing padj/FDR column")
        if issues:
            return _InspectedTable(
                header=header,
                gene_idx=gene_idx,
                logfc_idx=logfc_idx,
                padj_idx=padj_idx,
                pvalue_idx=pvalue_idx,
                valid_rows=(),
                n_invalid_skipped=0,
                issues=tuple(issues),
            )

        width = len(header)
        valid_rows: list[tuple[tuple[str, ...], float, float]] = []
        n_invalid_skipped = 0
        for raw_row in raw_rows:
            cells = tuple(str(cell) for cell in raw_row)
            if len(cells) < width:
                cells = cells + ("",) * (width - len(cells))
            elif len(cells) > width:
                cells = cells[:width]
            logfc = _parse_cell(cells[logfc_idx])
            padj = _parse_cell(cells[padj_idx])
            if logfc is None or padj is None:
                n_invalid_skipped += 1
                continue
            valid_rows.append((cells, logfc, padj))

        if not valid_rows:
            issues.append("volcano source contains no valid numeric DE rows")
        return _InspectedTable(
            header=header,
            gene_idx=gene_idx,
            logfc_idx=logfc_idx,
            padj_idx=padj_idx,
            pvalue_idx=pvalue_idx,
            valid_rows=tuple(valid_rows),
            n_invalid_skipped=n_invalid_skipped,
            issues=tuple(issues),
        )

    def _display_filters(self, spec: VisualizationSpec) -> dict[str, float]:
        filters = getattr(spec, "filters", None)
        raw_display_only = getattr(filters, "display_only", None)
        if not isinstance(raw_display_only, Mapping):
            return {}
        applied: dict[str, float] = {}
        for key in ("max_padj", "min_abs_logfc"):
            if key not in raw_display_only:
                continue
            number = _coerce_number(raw_display_only[key])
            if number is None:
                continue
            if key == "max_padj":
                if 0.0 <= number <= 1.0:
                    applied[key] = number
            elif number >= 0.0:
                applied[key] = number
        return applied

    def _result_threshold(self, result: Any, key: str, kind: str) -> float | None:
        for container_name in ("summary", "parameters"):
            container = _mapping_container(result, container_name)
            if container is None or key not in container:
                continue
            number = _coerce_number(container.get(key))
            if number is None:
                continue
            if kind == "padj" and 0.0 <= number <= 1.0:
                return number
            if kind == "logfc" and number >= 0.0:
                return number
        return None

    def _reference_lines(
        self, source: ResultArtifactSource, spec: VisualizationSpec
    ) -> dict[str, Any]:
        result = getattr(source, "result", None)
        default_padj = self._result_threshold(result, "padj_cutoff", "padj")
        default_logfc = self._result_threshold(result, "lfc_cutoff", "logfc")

        spec_padj = _spec_reference_value(spec, "padj_threshold")
        if spec_padj is not None and not (0.0 <= spec_padj <= 1.0):
            spec_padj = None
        spec_logfc = _spec_reference_value(spec, "logfc_threshold")
        if spec_logfc is not None and spec_logfc < 0.0:
            spec_logfc = None

        source_label = (
            "spec"
            if (spec_padj is not None or spec_logfc is not None)
            else "result_default"
        )
        padj = (
            spec_padj
            if spec_padj is not None
            else (
                default_padj
                if default_padj is not None
                else DEFAULT_PADJ_THRESHOLD
            )
        )
        logfc = (
            spec_logfc
            if spec_logfc is not None
            else (
                default_logfc
                if default_logfc is not None
                else DEFAULT_LOGFC_THRESHOLD
            )
        )
        return {
            "padj_threshold": padj,
            "logfc_threshold": logfc,
            "source": source_label,
        }


__all__ = [
    "ADAPTER_VERSION",
    "ChartAdapter",
    "ResultArtifactSource",
    "VisualizationData",
    "VolcanoAdapter",
]
