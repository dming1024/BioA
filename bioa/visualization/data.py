"""Chart data adapters for BioA 2.0 visualizations (WP2-C1).

Adapters project a validated result artifact into an in-memory
:class:`VisualizationData` view.  They are strictly read-only: source files are
never modified, display filters only hide rows from the in-memory view, and
reference lines are visual thresholds that never hide points.
"""

from __future__ import annotations

import csv
import gzip
import io
import math
import zipfile
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Protocol

from bioa.visualization.errors import VisualizationDataIntegrityError
from bioa.visualization.models import VisualizationSpec

ADAPTER_VERSION = "bioa.viz_adapter/v1"

DEFAULT_PADJ_THRESHOLD = 0.05
DEFAULT_LOGFC_THRESHOLD = 1.0

_GENE_ALIASES = ("gene", "gene_id", "symbol")
_LOGFC_ALIASES = ("logfc", "log2foldchange", "lfc")
_PADJ_ALIASES = ("padj", "fdr", "qvalue")
_PVALUE_ALIASES = ("pvalue", "pval")

_ENRICHMENT_PATHWAY_ALIASES = (
    "pathway",
    "term",
    "description",
    "name",
    "gene_set",
    "term_name",
    "id",
)
_ENRICHMENT_GENE_COUNT_ALIASES = (
    "n_genes",
    "n_overlap",
    "gene_count",
    "count",
    "overlap_size",
    "size",
    "ngenes",
)
_ENRICHMENT_FOLD_ALIASES = (
    "fold_enrichment",
    "fold",
    "fold_ratio",
    "enrichment_factor",
)
_ENRICHMENT_PADJ_ALIASES = (
    "padj",
    "p_adj",
    "fdr",
    "qvalue",
    "adjusted_pvalue",
)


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


def _decode_table_bytes(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeError:
            pass
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def _detect_delimiter(first_line: str, suffix: str) -> str:
    if suffix in {".tsv", ".tab"}:
        return "\t"
    counts = {
        "\t": first_line.count("\t"),
        ",": first_line.count(","),
        ";": first_line.count(";"),
    }
    best = max(counts, key=lambda char: counts[char])
    if counts[best] == 0:
        return "," if suffix == ".csv" else "\t"
    return best


def _xlsx_col_index(ref: str) -> int:
    letters: list[str] = []
    for char in ref:
        if char.isalpha():
            letters.append(char.upper())
        else:
            break
    if not letters:
        return 0
    value = 0
    for char in letters:
        value = value * 26 + (ord(char) - ord("A") + 1)
    return value - 1


def _xlsx_local_name(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _xlsx_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    try:
        raw = zf.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []
    strings: list[str] = []
    for element in root.iter():
        if _xlsx_local_name(element.tag) != "si":
            continue
        strings.append(
            "".join(
                text.text or ""
                for text in element.iter()
                if _xlsx_local_name(text.tag) == "t"
            )
        )
    return strings


def _xlsx_sheet_path(zf: zipfile.ZipFile) -> str:
    names = set(zf.namelist())
    try:
        rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rels.iter():
            target = rel.attrib.get("Target", "")
            if "worksheets/sheet" not in target:
                continue
            target = target.lstrip("/")
            if not target.startswith("xl/"):
                target = "xl/" + target
            if target in names:
                return target
    except (KeyError, ET.ParseError):
        pass
    candidates = sorted(
        name
        for name in names
        if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
    )
    if not candidates:
        raise ValueError("xlsx contains no worksheet")
    return candidates[0]


def _read_xlsx_table(path: Path) -> tuple[list[str], list[list[str]]]:
    if not zipfile.is_zipfile(path):
        raise ValueError(f"not a valid xlsx file: {path}")
    try:
        with zipfile.ZipFile(path) as zf:
            shared = _xlsx_shared_strings(zf)
            sheet_path = _xlsx_sheet_path(zf)
            sheet_xml = zf.read(sheet_path)
    except (KeyError, zipfile.BadZipFile, OSError) as exc:
        raise ValueError(f"cannot read xlsx {path}: {exc}") from exc
    try:
        root = ET.fromstring(sheet_xml)
    except ET.ParseError as exc:
        raise ValueError(f"cannot parse xlsx worksheet {path}: {exc}") from exc
    raw_rows: list[list[str]] = []
    for row_el in root.iter():
        if _xlsx_local_name(row_el.tag) != "row":
            continue
        cells: dict[int, str] = {}
        for cell in row_el:
            if _xlsx_local_name(cell.tag) != "c":
                continue
            ref = cell.attrib.get("r", "")
            index = (
                _xlsx_col_index(ref)
                if ref
                else (max(cells) + 1 if cells else 0)
            )
            cell_type = cell.attrib.get("t", "")
            value = ""
            if cell_type == "inlineStr":
                value = "".join(
                    text.text or ""
                    for text in cell.iter()
                    if _xlsx_local_name(text.tag) == "t"
                )
            else:
                for child in cell:
                    if _xlsx_local_name(child.tag) == "v":
                        value = child.text or ""
                        break
                if cell_type == "s":
                    try:
                        value = shared[int(value)]
                    except (ValueError, IndexError):
                        value = ""
            cells[index] = value
        if not cells:
            continue
        width = max(cells) + 1
        raw_rows.append([cells.get(i, "").strip() for i in range(width)])
    if not raw_rows:
        return [], []
    header = raw_rows[0]
    width = len(header)
    rows: list[list[str]] = []
    for row in raw_rows[1:]:
        if not any(cell.strip() for cell in row):
            continue
        if len(row) < width:
            row = row + [""] * (width - len(row))
        elif len(row) > width:
            row = row[:width]
        rows.append(row)
    return header, rows


def _read_local_table(path: Path) -> tuple[list[str], list[list[str]]]:
    """Read a CSV/TSV/TXT(.gz)/XLSX table locally with the stdlib only."""
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"file not found: {p}")
    suffix = p.suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        return _read_xlsx_table(p)
    if suffix == ".xls":
        raise ValueError(
            f"legacy .xls format is not supported ({p.name}); "
            "please save as .xlsx or .csv"
        )
    if suffix == ".gz":
        with gzip.open(p, "rb") as handle:
            raw = handle.read()
        suffix = Path(p.stem).suffix.lower()
    else:
        raw = p.read_bytes()
    text = _decode_table_bytes(raw)
    if not text.strip():
        return [], []
    first_line = next(
        (line for line in text.splitlines() if line.strip()), ""
    )
    delimiter = _detect_delimiter(first_line, suffix)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    header: list[str] | None = None
    rows: list[list[str]] = []
    for row in reader:
        if not row or all(not cell.strip() for cell in row):
            continue
        if header is None:
            header = [cell.strip().strip('"') for cell in row]
            continue
        rows.append([cell.strip() for cell in row])
    if header is None:
        return [], []
    width = len(header)
    normalized: list[list[str]] = []
    for row in rows:
        if len(row) < width:
            row = row + [""] * (width - len(row))
        elif len(row) > width:
            row = row[:width]
        normalized.append(row)
    return header, normalized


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
            raw_header, raw_rows = _read_local_table(artifact_path)
        except (OSError, ValueError, UnicodeError, csv.Error) as exc:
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


_PCA_GROUP_STATUSES = ("confirmed", "unconfirmed", "absent", "invalid")
_EMPTY_GROUP_METADATA: dict[str, Any] = {
    "status": "absent",
    "source_path": None,
    "source_sha256": None,
    "sample_column": None,
    "group_column": None,
    "dataset_id": None,
    "field_status": None,
    "assignments": {},
    "reason": None,
}


def _source_pca_metadata(source: ResultArtifactSource) -> Mapping[str, Any]:
    metadata = getattr(source, "metadata", None)
    if not isinstance(metadata, Mapping):
        return {}
    pca = metadata.get("pca")
    if isinstance(pca, Mapping):
        return pca
    if "group" in metadata or "matrix_origin" in metadata:
        return metadata
    return {}


def _optional_str(raw: Mapping[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if isinstance(value, str) and value.strip():
        return value
    return None


def _normalize_group_metadata(source: ResultArtifactSource) -> dict[str, Any]:
    pca_metadata = _source_pca_metadata(source)
    raw = pca_metadata.get("group") if isinstance(pca_metadata, Mapping) else None
    if not isinstance(raw, Mapping):
        return {
            **{
                key: (dict(value) if isinstance(value, dict) else value)
                for key, value in _EMPTY_GROUP_METADATA.items()
            }
        }
    raw_status = raw.get("status")
    status = raw_status if isinstance(raw_status, str) else ""
    reason = _optional_str(raw, "reason")
    if status not in _PCA_GROUP_STATUSES:
        status = "invalid"
        if reason is None:
            reason = f"invalid group status metadata: {raw_status!r}"
    assignments: dict[str, str] = {}
    if status == "confirmed":
        raw_assignments = raw.get("assignments")
        if not isinstance(raw_assignments, Mapping):
            status = "invalid"
            reason = reason or "invalid group assignments metadata"
        else:
            invalid = False
            for sample, group in raw_assignments.items():
                if (
                    not isinstance(sample, str)
                    or not sample.strip()
                    or not isinstance(group, str)
                    or not group.strip()
                ):
                    invalid = True
                    break
                assignments[sample] = group
            if invalid:
                status = "invalid"
                assignments = {}
                reason = reason or "invalid group assignments metadata"
    return {
        "status": status,
        "source_path": _optional_str(raw, "source_path"),
        "source_sha256": _optional_str(raw, "source_sha256"),
        "sample_column": _optional_str(raw, "sample_column"),
        "group_column": _optional_str(raw, "group_column"),
        "dataset_id": _optional_str(raw, "dataset_id"),
        "field_status": _optional_str(raw, "field_status"),
        "assignments": assignments,
        "reason": reason,
    }


@dataclass(frozen=True)
class _InspectedPca:
    header: tuple[str, ...]
    valid_rows: tuple[tuple[str, ...], ...]
    n_invalid_rows_skipped: int
    group: dict[str, Any]
    display_filters: dict[str, Any]
    issues: tuple[str, ...]


class PcaAdapter(ChartAdapter):
    """Adapter for sample x feature PCA matrices with confirmed group metadata."""

    chart_type = "pca"
    adapter_version = ADAPTER_VERSION

    def validate(
        self, source: ResultArtifactSource, spec: VisualizationSpec
    ) -> list[str]:
        return list(self._inspect(source, spec).issues)

    def load(
        self, source: ResultArtifactSource, spec: VisualizationSpec
    ) -> VisualizationData:
        inspected = self._inspect(source, spec)
        if inspected.issues:
            raise VisualizationDataIntegrityError(
                "source data is invalid for visualization: "
                + "; ".join(inspected.issues)
            )
        header = inspected.header
        samples = list(header[1:])
        group = dict(inspected.group)
        group["assignments"] = (
            dict(group.get("assignments") or {})
            if group.get("status") == "confirmed"
            else {}
        )
        display_filters = dict(inspected.display_filters)
        selected_groups = display_filters.get("groups")
        if selected_groups:
            selected = set(selected_groups)
            visible_indices = [
                index
                for index, sample in enumerate(samples)
                if group["assignments"].get(sample) in selected
            ]
        else:
            visible_indices = list(range(len(samples)))

        visible_header = (header[0],) + tuple(
            samples[index] for index in visible_indices
        )
        visible_rows = tuple(
            (cells[0],) + tuple(cells[index + 1] for index in visible_indices)
            for cells in inspected.valid_rows
        )
        n_total = len(samples)
        n_visible = len(visible_indices)
        pca_metadata = _source_pca_metadata(source)
        matrix_origin = pca_metadata.get("matrix_origin")
        if not isinstance(matrix_origin, str) or not matrix_origin.strip():
            artifact_id = str(
                getattr(getattr(source, "artifact", None), "artifact_id", "") or ""
            )
            matrix_origin = (
                artifact_id if artifact_id.startswith("input:") else "artifact"
            )
        metadata: dict[str, Any] = {
            "adapter_version": self.adapter_version,
            "source_sha256": getattr(source, "sha256", None),
            "source_path": str(Path(source.artifact_path)),
            "display_filters": display_filters,
            "n_total": n_total,
            "n_visible": n_visible,
            "n_filtered_out": n_total - n_visible,
            "n_features": len(inspected.valid_rows),
            "n_invalid_rows_skipped": inspected.n_invalid_rows_skipped,
            "sample_columns": [samples[index] for index in visible_indices],
            "matrix_origin": matrix_origin,
            "group": group,
        }
        return VisualizationData(
            chart_type=self.chart_type,
            adapter_version=self.adapter_version,
            header=visible_header,
            rows=visible_rows,
            metadata=metadata,
        )

    def _extract_groups_filter(
        self, spec: VisualizationSpec
    ) -> tuple[bool, list[str] | None, list[str]]:
        filters = getattr(spec, "filters", None)
        display_only = getattr(filters, "display_only", None)
        if not isinstance(display_only, Mapping) or "groups" not in display_only:
            return False, None, []
        raw = display_only["groups"]
        if not isinstance(raw, list):
            return (
                True,
                None,
                ["filters.display_only.groups must be a list of non-empty strings"],
            )
        if not raw:
            return (
                True,
                None,
                ["filters.display_only.groups must contain at least one group"],
            )
        normalized: list[str] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, str):
                return (
                    True,
                    None,
                    ["filters.display_only.groups entries must be strings"],
                )
            label = item.strip()
            if not label:
                return (
                    True,
                    None,
                    ["filters.display_only.groups entries must be non-empty"],
                )
            if label not in seen:
                seen.add(label)
                normalized.append(label)
        return True, normalized, []

    def _inspect(
        self, source: ResultArtifactSource, spec: VisualizationSpec
    ) -> _InspectedPca:
        artifact_path = Path(source.artifact_path)
        group = _normalize_group_metadata(source)
        requested_present, requested_groups, filter_issues = (
            self._extract_groups_filter(spec)
        )
        issues: list[str] = list(filter_issues)
        try:
            raw_header, raw_rows = _read_local_table(artifact_path)
        except (OSError, ValueError, UnicodeError, csv.Error) as exc:
            return _InspectedPca(
                header=(),
                valid_rows=(),
                n_invalid_rows_skipped=0,
                group=group,
                display_filters={},
                issues=tuple(
                    issues + [f"unable to read PCA matrix table: {exc}"]
                ),
            )
        header = tuple(str(cell) for cell in raw_header)
        width = len(header)
        if width < 3:
            issues.append("pca requires at least 2 sample columns")
        valid_rows: list[tuple[str, ...]] = []
        n_invalid_rows_skipped = 0
        if width >= 2:
            for raw_row in raw_rows:
                cells = tuple(str(cell) for cell in raw_row)
                if len(cells) < width:
                    cells = cells + ("",) * (width - len(cells))
                elif len(cells) > width:
                    cells = cells[:width]
                values = [_parse_cell(cells[index]) for index in range(1, width)]
                if any(value is None for value in values):
                    n_invalid_rows_skipped += 1
                    continue
                valid_rows.append(cells)
        elif raw_rows:
            n_invalid_rows_skipped = len(raw_rows)
        if len(valid_rows) < 2:
            issues.append("pca requires at least 2 numeric feature rows")

        samples = [str(sample) for sample in header[1:]] if width >= 2 else []
        assignments = group["assignments"] if group["status"] == "confirmed" else {}
        if group["status"] == "confirmed" and width >= 3:
            missing = [sample for sample in samples if sample not in assignments]
            if not assignments or missing:
                issues.append(
                    "confirmed group assignments do not cover all matrix samples"
                )

        display_filters: dict[str, Any] = {}
        if requested_present and not filter_issues:
            assert requested_groups is not None
            if group["status"] != "confirmed":
                issues.append(
                    "group filter requires confirmed group metadata "
                    f"(group status is {group['status']})"
                )
            else:
                known_groups = set(assignments.values())
                unknown = [
                    label
                    for label in requested_groups
                    if label not in known_groups
                ]
                if unknown:
                    issues.append(
                        "unknown group labels in filter: " + ", ".join(unknown)
                    )
                elif width >= 3:
                    selected = set(requested_groups)
                    visible_samples = [
                        sample
                        for sample in samples
                        if assignments.get(sample) in selected
                    ]
                    if not visible_samples:
                        issues.append("group filter excludes all samples")
                    else:
                        display_filters = {"groups": list(requested_groups)}
        return _InspectedPca(
            header=header,
            valid_rows=tuple(valid_rows),
            n_invalid_rows_skipped=n_invalid_rows_skipped,
            group=group,
            display_filters=display_filters,
            issues=tuple(issues),
        )


@dataclass(frozen=True)
class _EnrichmentTermRow:
    cells: tuple[str, ...]
    pathway: str
    n_genes: int
    fold_enrichment: float
    padj: float
    index: int


@dataclass(frozen=True)
class _InspectedEnrichment:
    header: tuple[str, ...]
    pathway_idx: int | None
    n_genes_idx: int | None
    fold_enrichment_idx: int | None
    padj_idx: int | None
    valid_rows: tuple[_EnrichmentTermRow, ...]
    n_invalid_skipped: int
    issues: tuple[str, ...]


def _parse_gene_count(value: str) -> int | None:
    number = _parse_cell(value)
    if number is None or number < 0.0:
        return None
    rounded = int(round(number))
    if abs(number - rounded) > 1e-9:
        return None
    return rounded


class EnrichmentDotplotAdapter(ChartAdapter):
    """Adapter for enrichment result tables (enrichment dotplot MVP).

    Primary columns are ``pathway``, ``n_genes``, ``fold_enrichment`` and
    ``padj``.  Documented lenient aliases are accepted (``term`` /
    ``description`` for pathway, ``n_overlap`` / ``gene_count`` for n_genes,
    ``fdr`` / ``qvalue`` for padj).  Invalid/non-finite rows are skipped and
    counted; display filters only hide rows from the in-memory view.
    """

    chart_type = "enrichment_dotplot"
    adapter_version = ADAPTER_VERSION

    def validate(
        self, source: ResultArtifactSource, spec: VisualizationSpec
    ) -> list[str]:
        inspected = self._inspect(source)
        display_filters, filter_issues = self._display_filters(spec)
        issues = list(inspected.issues) + list(filter_issues)
        if not issues:
            visible = self._apply_display_filters(
                inspected.valid_rows, display_filters
            )
            if not visible:
                issues.append("display filters exclude all enrichment terms")
        return issues

    def load(
        self, source: ResultArtifactSource, spec: VisualizationSpec
    ) -> VisualizationData:
        inspected = self._inspect(source)
        display_filters, filter_issues = self._display_filters(spec)
        issues = list(inspected.issues) + list(filter_issues)
        visible: list[_EnrichmentTermRow] = []
        if not issues:
            visible = self._apply_display_filters(
                inspected.valid_rows, display_filters
            )
            if not visible:
                issues.append("display filters exclude all enrichment terms")
        if issues:
            raise VisualizationDataIntegrityError(
                "enrichment dotplot source data is invalid: "
                + "; ".join(issues)
            )
        assert inspected.pathway_idx is not None
        assert inspected.n_genes_idx is not None
        assert inspected.fold_enrichment_idx is not None
        assert inspected.padj_idx is not None

        n_total = len(inspected.valid_rows)
        n_visible = len(visible)
        metadata: dict[str, Any] = {
            "adapter_version": self.adapter_version,
            "source_sha256": getattr(source, "sha256", None),
            "source_path": str(Path(source.artifact_path)),
            "display_filters": dict(display_filters),
            "n_total": n_total,
            "n_visible": n_visible,
            "n_filtered_out": n_total - n_visible,
            "n_invalid_rows_skipped": inspected.n_invalid_skipped,
            "max_padj": display_filters.get("max_padj"),
            "min_gene_count": display_filters.get("min_gene_count"),
            "top_n": display_filters.get("top_n"),
            "columns": {
                "pathway": inspected.header[inspected.pathway_idx],
                "n_genes": inspected.header[inspected.n_genes_idx],
                "fold_enrichment": inspected.header[
                    inspected.fold_enrichment_idx
                ],
                "padj": inspected.header[inspected.padj_idx],
            },
            "terms": [
                {
                    "pathway": row.pathway,
                    "n_genes": row.n_genes,
                    "fold_enrichment": row.fold_enrichment,
                    "padj": row.padj,
                }
                for row in visible
            ],
        }
        return VisualizationData(
            chart_type=self.chart_type,
            adapter_version=self.adapter_version,
            header=inspected.header,
            rows=tuple(row.cells for row in visible),
            metadata=metadata,
        )

    def _inspect(self, source: ResultArtifactSource) -> _InspectedEnrichment:
        artifact_path = Path(source.artifact_path)
        try:
            raw_header, raw_rows = _read_local_table(artifact_path)
        except (OSError, ValueError, UnicodeError, csv.Error) as exc:
            return _InspectedEnrichment(
                header=(),
                pathway_idx=None,
                n_genes_idx=None,
                fold_enrichment_idx=None,
                padj_idx=None,
                valid_rows=(),
                n_invalid_skipped=0,
                issues=(
                    f"unable to read enrichment dotplot source table: {exc}",
                ),
            )
        header = tuple(str(cell) for cell in raw_header)
        normalized = [_normalize_name(cell) for cell in header]
        pathway_idx = _find_column(normalized, _ENRICHMENT_PATHWAY_ALIASES)
        n_genes_idx = _find_column(normalized, _ENRICHMENT_GENE_COUNT_ALIASES)
        fold_idx = _find_column(normalized, _ENRICHMENT_FOLD_ALIASES)
        padj_idx = _find_column(normalized, _ENRICHMENT_PADJ_ALIASES)

        issues: list[str] = []
        if pathway_idx is None:
            issues.append("missing pathway/term column")
        if n_genes_idx is None:
            issues.append("missing n_genes column")
        if fold_idx is None:
            issues.append("missing fold_enrichment column")
        if padj_idx is None:
            issues.append("missing padj/FDR column")
        if issues:
            return _InspectedEnrichment(
                header=header,
                pathway_idx=pathway_idx,
                n_genes_idx=n_genes_idx,
                fold_enrichment_idx=fold_idx,
                padj_idx=padj_idx,
                valid_rows=(),
                n_invalid_skipped=0,
                issues=tuple(issues),
            )

        width = len(header)
        valid_rows: list[_EnrichmentTermRow] = []
        n_invalid_skipped = 0
        for index, raw_row in enumerate(raw_rows):
            cells = tuple(str(cell) for cell in raw_row)
            if len(cells) < width:
                cells = cells + ("",) * (width - len(cells))
            elif len(cells) > width:
                cells = cells[:width]
            pathway = cells[pathway_idx].strip()
            n_genes = _parse_gene_count(cells[n_genes_idx])
            fold = _parse_cell(cells[fold_idx])
            padj = _parse_cell(cells[padj_idx])
            if (
                not pathway
                or n_genes is None
                or fold is None
                or fold < 0.0
                or padj is None
                or not (0.0 <= padj <= 1.0)
            ):
                n_invalid_skipped += 1
                continue
            valid_rows.append(
                _EnrichmentTermRow(
                    cells=cells,
                    pathway=pathway,
                    n_genes=n_genes,
                    fold_enrichment=fold,
                    padj=padj,
                    index=index,
                )
            )
        if not valid_rows:
            issues.append("enrichment dotplot source contains no valid term rows")
        return _InspectedEnrichment(
            header=header,
            pathway_idx=pathway_idx,
            n_genes_idx=n_genes_idx,
            fold_enrichment_idx=fold_idx,
            padj_idx=padj_idx,
            valid_rows=tuple(valid_rows),
            n_invalid_skipped=n_invalid_skipped,
            issues=tuple(issues),
        )

    def _display_filters(
        self, spec: VisualizationSpec
    ) -> tuple[dict[str, Any], list[str]]:
        filters = getattr(spec, "filters", None)
        raw = getattr(filters, "display_only", None)
        if not isinstance(raw, Mapping):
            return {}, []
        applied: dict[str, Any] = {}
        issues: list[str] = []
        if "max_padj" in raw:
            value = raw["max_padj"]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                issues.append(
                    "filters.display_only.max_padj must be a finite number"
                )
            else:
                try:
                    number: float | None = float(value)
                except OverflowError:
                    number = None
                if number is None or not math.isfinite(number):
                    issues.append(
                        "filters.display_only.max_padj must be a finite number"
                    )
                elif not (0.0 <= number <= 1.0):
                    issues.append(
                        "filters.display_only.max_padj must be within [0, 1]"
                    )
                else:
                    applied["max_padj"] = number
        if "min_gene_count" in raw:
            value = raw["min_gene_count"]
            if isinstance(value, bool) or not isinstance(value, int):
                issues.append(
                    "filters.display_only.min_gene_count must be an integer"
                )
            elif value < 0:
                issues.append(
                    "filters.display_only.min_gene_count must be >= 0"
                )
            else:
                applied["min_gene_count"] = value
        if "top_n" in raw:
            value = raw["top_n"]
            if isinstance(value, bool) or not isinstance(value, int):
                issues.append("filters.display_only.top_n must be an integer")
            elif value < 1:
                issues.append("filters.display_only.top_n must be >= 1")
            else:
                applied["top_n"] = value
        return applied, issues

    def _apply_display_filters(
        self,
        rows: Sequence[_EnrichmentTermRow],
        display_filters: Mapping[str, Any],
    ) -> list[_EnrichmentTermRow]:
        max_padj = display_filters.get("max_padj")
        min_gene_count = display_filters.get("min_gene_count")
        top_n = display_filters.get("top_n")
        filtered = [
            row
            for row in rows
            if (max_padj is None or row.padj <= max_padj)
            and (min_gene_count is None or row.n_genes >= min_gene_count)
        ]
        ordered = sorted(
            filtered,
            key=lambda row: (
                row.padj,
                -row.fold_enrichment,
                row.pathway,
                row.index,
            ),
        )
        if top_n is not None:
            ordered = ordered[:top_n]
        return ordered


__all__ = [
    "ADAPTER_VERSION",
    "ChartAdapter",
    "EnrichmentDotplotAdapter",
    "PcaAdapter",
    "ResultArtifactSource",
    "VisualizationData",
    "VolcanoAdapter",
]
