"""Staged render artifact publication, reconciliation and regeneration (WP2-C1).

Rendering happens outside database write transactions into a unique staging
directory.  The staged SVG plus its metadata are validated before a short
``BEGIN IMMEDIATE`` transaction publishes the final canonical artifact
exclusively and inserts the immutable version row via the repository hooks.
No claim of cross-filesystem/SQLite atomicity is made; stale staging files,
orphan final files and missing artifacts have explicit recovery paths.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from bioa.db.models import Visualization, VisualizationVersion
from bioa.presentation import renderer_registry
from bioa.visualization import service, versioning
from bioa.visualization.data import VisualizationData
from bioa.visualization.errors import (
    VisualizationArtifactIntegrityError,
    VisualizationDataIntegrityError,
    VisualizationError,
    VisualizationPublicationError,
)
from bioa.visualization.models import (
    VisualizationAnnotations,
    VisualizationSpec,
)
from bioa.visualization.registry import (
    ChartRegistration,
    get_chart_registration,
)
from bioa.visualization.validators import (
    VisualizationSpecError,
    normalize_sha256,
    validate_visualization_spec,
)

STAGING_DIRNAME = ".staging"
VISUALIZATIONS_DIRNAME = "visualizations"

_SHA256_PREFIX = "sha256:"
_HASH_CHUNK_SIZE = 1 << 20
_STAGING_FILENAME = "render.svg"

_COMMON_REQUIRED_METADATA_KEYS: tuple[str, ...] = (
    "visualization_id",
    "visualization_version_id",
    "visualization_version_number",
    "spec_schema_version",
    "analysis_result_id",
    "source_result_id",
    "data_ref",
    "adapter_version",
    "renderer",
    "analysis_rerun",
    "display_filters",
    "n_total",
    "n_visible",
    "n_filtered_out",
)

_VOLCANO_REQUIRED_METADATA_KEYS: tuple[str, ...] = (
    "reference_lines",
    "n_up",
    "n_down",
    "n_not_significant",
    "labeled_genes",
    "top_n_up",
    "top_n_down",
)

_PCA_REQUIRED_METADATA_KEYS: tuple[str, ...] = (
    "n_features",
    "group",
)

_COMMON_COUNT_KEYS: tuple[str, ...] = (
    "n_total",
    "n_visible",
    "n_filtered_out",
)

_VOLCANO_COUNT_KEYS: tuple[str, ...] = (
    "n_up",
    "n_down",
    "n_not_significant",
    "top_n_up",
    "top_n_down",
)

_PCA_GROUP_STATUSES: tuple[str, ...] = (
    "confirmed",
    "unconfirmed",
    "absent",
    "invalid",
)


def _chart_specific_required_metadata_keys(
    chart_type: str,
) -> tuple[str, ...]:
    if chart_type == "pca":
        return _PCA_REQUIRED_METADATA_KEYS
    if chart_type == "volcano":
        return _VOLCANO_REQUIRED_METADATA_KEYS
    if chart_type == "enrichment_dotplot":
        # Common metadata + counts (n_total/n_visible/n_filtered_out) suffice;
        # enrichment_dotplot adds no chart-specific required metadata keys.
        return ()
    return ()


def _required_metadata_keys(chart_type: str) -> tuple[str, ...]:
    return (
        _COMMON_REQUIRED_METADATA_KEYS
        + _chart_specific_required_metadata_keys(chart_type)
    )


@dataclass(frozen=True)
class StagedRender:
    """Validated render output waiting in staging for DB publication."""

    visualization_id: str
    version_id: str
    version_number: int
    parent_version_id: str | None
    renderer: str
    staging_dir: Path
    staging_path: Path
    final_path: Path
    svg: str
    metadata: dict[str, Any]
    sha256: str
    spec: VisualizationSpec | None = None

    def output_ref(self) -> dict[str, Any]:
        return {
            "path": str(self.final_path),
            "sha256": self.sha256,
            "format": "svg",
            "renderer": self.renderer,
        }

    def cleanup_staging(self) -> None:
        shutil.rmtree(self.staging_dir, ignore_errors=True)


@dataclass(frozen=True)
class ReconcileReport:
    """Summary of filesystem-level reconciliation work."""

    removed_staging_paths: list[str]
    removed_orphan_files: list[str]
    missing_referenced_files: list[dict[str, Any]]


def canonical_artifact_path(
    output_root: str | Path,
    visualization_id: str,
    version_number: int,
    renderer: str = "volcano",
) -> Path:
    """Return the deterministic canonical path for a version's render artifact."""
    if (
        not isinstance(version_number, int)
        or isinstance(version_number, bool)
        or version_number < 1
    ):
        raise VisualizationPublicationError(
            "version_number must be a positive integer"
        )
    viz_id = str(visualization_id or "").strip()
    if not viz_id or "/" in viz_id or "\\" in viz_id or viz_id in {".", ".."}:
        raise VisualizationPublicationError(
            f"invalid visualization_id for artifact path: {visualization_id!r}"
        )
    renderer_name = str(renderer or "").strip()
    if (
        not renderer_name
        or "/" in renderer_name
        or "\\" in renderer_name
        or renderer_name in {".", ".."}
    ):
        raise VisualizationPublicationError(
            f"invalid renderer name for artifact path: {renderer!r}"
        )
    return (
        Path(output_root)
        / VISUALIZATIONS_DIRNAME
        / viz_id
        / f"v{version_number}"
        / f"{renderer_name}.svg"
    ).resolve()


def _sha256_bytes(data: bytes) -> str:
    return _SHA256_PREFIX + hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK_SIZE), b""):
            hasher.update(chunk)
    return _SHA256_PREFIX + hasher.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _resolve_renderer(registration: ChartRegistration) -> Any:
    try:
        return renderer_registry.default_registry().get(registration.renderer_name)
    except KeyError as exc:
        raise VisualizationPublicationError(
            f"unknown renderer {registration.renderer_name!r}"
        ) from exc


def _validate_svg(svg: Any) -> str:
    if not isinstance(svg, str) or not svg.strip():
        raise VisualizationPublicationError("rendered SVG is empty")
    try:
        root = ET.fromstring(svg)
    except (ET.ParseError, ValueError) as exc:
        raise VisualizationPublicationError(
            "rendered SVG is not valid XML"
        ) from exc
    tag = root.tag if isinstance(root.tag, str) else ""
    local = tag.rsplit("}", 1)[-1]
    if local.lower() != "svg":
        raise VisualizationPublicationError(
            "rendered XML root element is not <svg>"
        )
    return svg


def _validate_metadata(
    metadata: dict[str, Any],
    *,
    spec: VisualizationSpec,
    version_id: str,
    version_number: int,
    registration: ChartRegistration,
) -> None:
    chart_type = spec.chart_type
    required_keys = _required_metadata_keys(chart_type)
    missing = [key for key in required_keys if key not in metadata]
    if missing:
        raise VisualizationPublicationError(
            f"rendered metadata missing required keys: {missing}"
        )
    if metadata.get("visualization_id") != spec.visualization_id:
        raise VisualizationPublicationError(
            "rendered metadata visualization_id does not match spec"
        )
    if metadata.get("visualization_version_id") != version_id:
        raise VisualizationPublicationError(
            "rendered metadata visualization_version_id does not match staged version"
        )
    version_value = metadata.get("visualization_version_number")
    if (
        not _is_int(version_value)
        or version_value != version_number
    ):
        raise VisualizationPublicationError(
            "rendered metadata visualization_version_number does not match staged version"
        )
    if metadata.get("spec_schema_version") != spec.schema_version:
        raise VisualizationPublicationError(
            "rendered metadata spec_schema_version does not match spec"
        )
    if metadata.get("analysis_result_id") != spec.analysis_result_id:
        raise VisualizationPublicationError(
            "rendered metadata analysis_result_id does not match spec"
        )
    source_result_id = metadata.get("source_result_id")
    if not isinstance(source_result_id, str) or not source_result_id.strip():
        raise VisualizationPublicationError(
            "rendered metadata source_result_id must be a non-empty string"
        )
    if source_result_id != spec.analysis_result_id:
        raise VisualizationPublicationError(
            "rendered metadata source_result_id must equal analysis_result_id"
        )
    data_ref = metadata.get("data_ref")
    if not isinstance(data_ref, dict):
        raise VisualizationPublicationError(
            "rendered metadata data_ref must be an object"
        )
    if "artifact_id" not in data_ref or "content_hash" not in data_ref:
        raise VisualizationPublicationError(
            "rendered metadata data_ref requires artifact_id and content_hash"
        )
    if data_ref.get("artifact_id") != spec.data_ref.artifact_id:
        raise VisualizationPublicationError(
            "rendered metadata data_ref.artifact_id does not match spec"
        )
    if data_ref.get("content_hash") != spec.data_ref.content_hash:
        raise VisualizationPublicationError(
            "rendered metadata data_ref.content_hash does not match spec"
        )
    if not isinstance(metadata.get("adapter_version"), str) or not metadata[
        "adapter_version"
    ].strip():
        raise VisualizationPublicationError(
            "rendered metadata adapter_version must be a non-empty string"
        )
    if metadata.get("adapter_version") != registration.adapter_version:
        raise VisualizationPublicationError(
            "rendered metadata adapter_version does not match registry"
        )
    if metadata.get("renderer") != registration.renderer_name:
        raise VisualizationPublicationError(
            "rendered metadata renderer does not match registry"
        )
    if metadata.get("analysis_rerun") is not False:
        raise VisualizationPublicationError(
            "rendered metadata analysis_rerun must be false"
        )
    if not isinstance(metadata.get("display_filters"), dict):
        raise VisualizationPublicationError(
            "rendered metadata display_filters must be an object"
        )
    for key in _COMMON_COUNT_KEYS:
        value = metadata.get(key)
        if not _is_int(value) or value < 0:
            raise VisualizationPublicationError(
                f"rendered metadata {key} must be a non-negative integer"
            )
    if chart_type == "volcano":
        if not isinstance(metadata.get("reference_lines"), dict):
            raise VisualizationPublicationError(
                "rendered metadata reference_lines must be an object"
            )
        for key in _VOLCANO_COUNT_KEYS:
            value = metadata.get(key)
            if not _is_int(value) or value < 0:
                raise VisualizationPublicationError(
                    f"rendered metadata {key} must be a non-negative integer"
                )
        labeled = metadata.get("labeled_genes")
        if not isinstance(labeled, list) or not all(
            isinstance(item, str) for item in labeled
        ):
            raise VisualizationPublicationError(
                "rendered metadata labeled_genes must be a list of strings"
            )
    elif chart_type == "pca":
        n_features = metadata.get("n_features")
        if not _is_int(n_features) or n_features < 0:
            raise VisualizationPublicationError(
                "rendered metadata n_features must be a non-negative integer"
            )
        group = metadata.get("group")
        if not isinstance(group, dict):
            raise VisualizationPublicationError(
                "rendered metadata group must be an object"
            )
        status = group.get("status")
        if status not in _PCA_GROUP_STATUSES:
            raise VisualizationPublicationError(
                "rendered metadata group.status must be one of "
                + ", ".join(_PCA_GROUP_STATUSES)
            )
        if not isinstance(group.get("assignments"), dict):
            raise VisualizationPublicationError(
                "rendered metadata group.assignments must be an object"
            )


def _canonicalize_spec_content_hash(
    spec: VisualizationSpec,
) -> VisualizationSpec:
    """Normalize ``spec.data_ref.content_hash`` to canonical ``sha256:<hex>``."""
    try:
        canonical_hash = normalize_sha256(spec.data_ref.content_hash)
    except VisualizationDataIntegrityError as exc:
        raise VisualizationPublicationError(str(exc)) from exc
    if canonical_hash == spec.data_ref.content_hash:
        return spec
    copied = spec.model_copy(deep=True)
    copied.data_ref = copied.data_ref.model_copy(
        update={"content_hash": canonical_hash}
    )
    return copied


def _render_staging(
    *,
    output_root: str | Path,
    spec: VisualizationSpec,
    data: VisualizationData,
    registration: ChartRegistration,
    version_id: str,
    version_number: int,
    parent_version_id: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
    check_final_exists: bool = True,
) -> StagedRender:
    if isinstance(spec, dict):
        try:
            spec = validate_visualization_spec(spec)
        except VisualizationSpecError as exc:
            raise VisualizationPublicationError(
                f"invalid visualization spec: {exc}"
            ) from exc
    if not isinstance(spec, VisualizationSpec):
        raise VisualizationPublicationError(
            "spec must be a VisualizationSpec"
        )
    spec = _canonicalize_spec_content_hash(spec)
    if not isinstance(version_id, str) or not version_id.strip():
        raise VisualizationPublicationError("version_id must be a non-empty string")
    if not _is_int(version_number) or version_number < 1:
        raise VisualizationPublicationError(
            "version_number must be a positive integer"
        )
    if parent_version_id is not None and (
        not isinstance(parent_version_id, str) or not parent_version_id.strip()
    ):
        raise VisualizationPublicationError(
            "parent_version_id must be a non-empty string or None"
        )
    if extra_metadata is not None and not isinstance(extra_metadata, dict):
        raise VisualizationPublicationError(
            "extra_metadata must be a dict or None"
        )
    if spec.chart_type != registration.chart_type:
        raise VisualizationPublicationError(
            f"spec chart_type {spec.chart_type!r} does not match registration "
            f"{registration.chart_type!r}"
        )

    final_path = canonical_artifact_path(
        output_root,
        spec.visualization_id,
        version_number,
        registration.renderer_name,
    )
    if check_final_exists and (final_path.exists() or final_path.is_symlink()):
        raise VisualizationPublicationError(
            f"final artifact already exists: {final_path}"
        )

    chart_type = spec.chart_type
    required_keys = _required_metadata_keys(chart_type)
    adapter_metadata = dict(data.metadata or {})
    annotations = spec.annotations if isinstance(spec.annotations, dict) else {}
    display_filters = adapter_metadata.get("display_filters")
    if not isinstance(display_filters, dict):
        display_filters = dict(spec.filters.display_only or {})
    raw_reference_lines: dict[str, Any] | None = None
    if chart_type == "volcano":
        candidate = adapter_metadata.get("reference_lines")
        if not isinstance(candidate, dict):
            annotation_ref = annotations.get("reference_lines")
            if isinstance(annotation_ref, dict):
                candidate = dict(annotation_ref)
        if isinstance(candidate, dict):
            raw_reference_lines = dict(candidate)

    core_metadata: dict[str, Any] = {
        "visualization_id": spec.visualization_id,
        "visualization_version_id": version_id,
        "visualization_version_number": version_number,
        "spec_schema_version": spec.schema_version,
        "analysis_result_id": spec.analysis_result_id,
        "source_result_id": spec.analysis_result_id,
        "data_ref": {
            "artifact_id": spec.data_ref.artifact_id,
            "content_hash": spec.data_ref.content_hash,
        },
        "adapter_version": registration.adapter_version,
        "renderer": registration.renderer_name,
        "analysis_rerun": False,
    }

    renderer_extra: dict[str, Any] = dict(adapter_metadata)
    if extra_metadata:
        for key, value in extra_metadata.items():
            if key in required_keys:
                continue
            renderer_extra.setdefault(key, value)
    renderer_extra.update(core_metadata)
    renderer_extra["display_filters"] = display_filters
    if isinstance(raw_reference_lines, dict):
        renderer_extra["reference_lines"] = dict(raw_reference_lines)
    for key in _COMMON_COUNT_KEYS:
        if key in adapter_metadata:
            renderer_extra[key] = adapter_metadata[key]

    params: dict[str, Any] = {}
    if chart_type == "pca":
        try:
            annotation_model = VisualizationAnnotations.model_validate(
                annotations
            )
        except ValidationError as exc:
            raise VisualizationPublicationError(
                f"invalid PCA annotations: {exc}"
            ) from exc
        group_metadata = adapter_metadata.get("group")
        group_assignments: dict[str, Any] = {}
        if (
            isinstance(group_metadata, dict)
            and group_metadata.get("status") == "confirmed"
        ):
            raw_assignments = group_metadata.get("assignments")
            if isinstance(raw_assignments, dict):
                group_assignments = dict(raw_assignments)
        show_labels = annotation_model.show_labels
        params["group_assignments"] = group_assignments
        params["highlight_samples"] = list(annotation_model.highlight_samples)
        params["show_labels"] = True if show_labels is None else show_labels
        params["display_filters"] = display_filters
        params["extra_metadata"] = renderer_extra
    elif chart_type == "volcano":
        if isinstance(raw_reference_lines, dict):
            params["reference_lines"] = dict(raw_reference_lines)
        if isinstance(annotations.get("highlight_genes"), list):
            params["highlight_genes"] = list(annotations["highlight_genes"])
        if annotations.get("top_n_up") is not None:
            params["top_n_up"] = annotations["top_n_up"]
        if annotations.get("top_n_down") is not None:
            params["top_n_down"] = annotations["top_n_down"]
        params["display_filters"] = display_filters
        params["extra_metadata"] = renderer_extra
    elif chart_type == "enrichment_dotplot":
        try:
            annotation_model = VisualizationAnnotations.model_validate(
                annotations
            )
        except ValidationError as exc:
            raise VisualizationPublicationError(
                f"invalid enrichment annotations: {exc}"
            ) from exc
        params["highlight_terms"] = list(annotation_model.highlight_terms)
        params["display_filters"] = display_filters
        params["extra_metadata"] = renderer_extra
    else:
        params["display_filters"] = display_filters
        params["extra_metadata"] = renderer_extra

    staging_root = Path(output_root) / VISUALIZATIONS_DIRNAME / STAGING_DIRNAME
    staging_dir: Path | None = None
    try:
        staging_root.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(
            tempfile.mkdtemp(prefix="render-", dir=str(staging_root))
        )
        staging_path = staging_dir / _STAGING_FILENAME

        try:
            renderer = _resolve_renderer(registration)
            figure = renderer.render(
                data.to_table(), style=spec.style, params=params
            )
        except VisualizationPublicationError:
            raise
        except Exception as exc:
            raise VisualizationPublicationError(
                f"renderer {registration.renderer_name!r} failed: {exc}"
            ) from exc

        if figure is None:
            raise VisualizationPublicationError("renderer returned no figure")
        figure_metadata = getattr(figure, "metadata", None)
        if not isinstance(figure_metadata, dict):
            raise VisualizationPublicationError(
                "renderer returned non-dict metadata"
            )
        svg = _validate_svg(getattr(figure, "svg", None))

        for key, expected in core_metadata.items():
            if key in figure_metadata and figure_metadata.get(key) != expected:
                raise VisualizationPublicationError(
                    f"renderer metadata {key} does not match expected value"
                )
        metadata: dict[str, Any] = dict(adapter_metadata)
        metadata.update(figure_metadata)
        for key, value in renderer_extra.items():
            metadata.setdefault(key, value)
        metadata.update(core_metadata)
        metadata["display_filters"] = display_filters
        if (
            chart_type == "volcano"
            and not isinstance(metadata.get("reference_lines"), dict)
            and isinstance(raw_reference_lines, dict)
        ):
            metadata["reference_lines"] = dict(raw_reference_lines)

        _validate_metadata(
            metadata,
            spec=spec,
            version_id=version_id,
            version_number=version_number,
            registration=registration,
        )
        if check_final_exists and (final_path.exists() or final_path.is_symlink()):
            raise VisualizationPublicationError(
                f"final artifact already exists: {final_path}"
            )

        data_bytes = svg.encode("utf-8")
        _atomic_write_bytes(staging_path, data_bytes)
        sha256 = _sha256_bytes(data_bytes)
        return StagedRender(
            visualization_id=spec.visualization_id,
            version_id=version_id,
            version_number=version_number,
            parent_version_id=parent_version_id,
            renderer=registration.renderer_name,
            staging_dir=staging_dir,
            staging_path=staging_path,
            final_path=final_path,
            svg=svg,
            metadata=metadata,
            sha256=sha256,
            spec=spec,
        )
    except BaseException as exc:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)
        if isinstance(exc, VisualizationPublicationError):
            raise
        if isinstance(exc, Exception):
            raise VisualizationPublicationError(
                f"failed to stage visualization artifact: {exc}"
            ) from exc
        raise


def render_to_staging(
    *,
    output_root: str | Path,
    spec: VisualizationSpec,
    data: VisualizationData,
    registration: ChartRegistration,
    version_id: str,
    version_number: int,
    parent_version_id: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> StagedRender:
    """Render a validated visualization into a unique staging directory."""
    return _render_staging(
        output_root=output_root,
        spec=spec,
        data=data,
        registration=registration,
        version_id=version_id,
        version_number=version_number,
        parent_version_id=parent_version_id,
        extra_metadata=extra_metadata,
        check_final_exists=True,
    )


def _publish_file_exclusive(source: Path, target: Path) -> None:
    if target.exists() or target.is_symlink():
        raise VisualizationPublicationError(
            f"final artifact already exists: {target}"
        )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise VisualizationPublicationError(
            f"unable to create artifact directory {target.parent}: {exc}"
        ) from exc
    try:
        os.link(source, target)
        return
    except FileExistsError as exc:
        raise VisualizationPublicationError(
            f"final artifact already exists: {target}"
        ) from exc
    except OSError as exc:
        if exc.errno not in {
            errno.EXDEV,
            errno.EPERM,
            errno.ENOTSUP,
            errno.EOPNOTSUPP,
            errno.EACCES,
            errno.EMLINK,
        }:
            raise VisualizationPublicationError(
                f"failed to publish artifact {target}: {exc}"
            ) from exc

    # Fallback for filesystems without hard-link support: exclusive copy.
    try:
        data = source.read_bytes()
    except OSError as exc:
        raise VisualizationPublicationError(
            f"unable to read staged artifact {source}: {exc}"
        ) from exc
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(target), flags, 0o644)
    except FileExistsError as exc:
        raise VisualizationPublicationError(
            f"final artifact already exists: {target}"
        ) from exc
    except OSError as exc:
        raise VisualizationPublicationError(
            f"failed to publish artifact {target}: {exc}"
        ) from exc
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            target.unlink()
        except OSError:
            pass
        raise


def _cleanup_final_file(target: Path) -> None:
    try:
        if target.exists() or target.is_symlink():
            target.unlink()
    except OSError:  # pragma: no cover - cleanup best effort
        pass


def _validate_staged_for_publish(staged: StagedRender) -> VisualizationSpec:
    """Verify a staged render is internally consistent and canonical.

    Rejects hand-built or mismatched staged renders before any DB write or
    final file publication.
    """
    if staged.spec is None:
        raise VisualizationPublicationError(
            "staged render is missing its visualization spec"
        )
    if not isinstance(staged.spec, VisualizationSpec):
        raise VisualizationPublicationError(
            "staged spec must be a VisualizationSpec"
        )
    spec = _canonicalize_spec_content_hash(staged.spec)
    if not isinstance(staged.version_id, str) or not staged.version_id.strip():
        raise VisualizationPublicationError(
            "staged version_id must be a non-empty string"
        )
    if not _is_int(staged.version_number) or staged.version_number < 1:
        raise VisualizationPublicationError(
            "staged version_number must be a positive integer"
        )
    if not isinstance(staged.visualization_id, str) or not staged.visualization_id.strip():
        raise VisualizationPublicationError(
            "staged visualization_id must be a non-empty string"
        )
    if not isinstance(staged.renderer, str) or not staged.renderer.strip():
        raise VisualizationPublicationError(
            "staged renderer must be a non-empty string"
        )
    if staged.visualization_id != spec.visualization_id:
        raise VisualizationPublicationError(
            "staged visualization_id does not match spec"
        )
    if not isinstance(staged.metadata, dict):
        raise VisualizationPublicationError("staged metadata must be a dict")

    final_path = Path(staged.final_path)
    try:
        resolved_final = final_path.resolve()
    except OSError as exc:
        raise VisualizationPublicationError(
            f"unable to resolve staged final_path {final_path}: {exc}"
        ) from exc
    parts = resolved_final.parts
    if (
        len(parts) < 5
        or parts[-1] != f"{staged.renderer}.svg"
        or parts[-2] != f"v{staged.version_number}"
        or parts[-3] != staged.visualization_id
        or parts[-4] != VISUALIZATIONS_DIRNAME
    ):
        raise VisualizationPublicationError(
            f"staged final_path is not in the canonical artifact layout: {final_path}"
        )
    output_root = Path(*parts[:-4])
    expected_final = canonical_artifact_path(
        output_root,
        staged.visualization_id,
        staged.version_number,
        staged.renderer,
    )
    if final_path != expected_final:
        raise VisualizationPublicationError(
            f"staged final_path {final_path} does not match canonical artifact "
            f"path {expected_final}"
        )

    try:
        registration = get_chart_registration(spec.chart_type)
    except VisualizationError as exc:
        raise VisualizationPublicationError(
            f"unsupported chart type for publication: {spec.chart_type!r}"
        ) from exc
    if staged.renderer != registration.renderer_name:
        raise VisualizationPublicationError(
            f"staged renderer {staged.renderer!r} does not match registered "
            f"renderer {registration.renderer_name!r} for chart_type "
            f"{spec.chart_type!r}"
        )
    _validate_metadata(
        staged.metadata,
        spec=spec,
        version_id=staged.version_id,
        version_number=staged.version_number,
        registration=registration,
    )
    return spec


def publish_staged_version(
    db: Session,
    *,
    staged: StagedRender,
    project_id: str | None,
    operation: str,
    user_request: str | None = None,
    expected_parent_version_id: str | None = None,
    expected_version_number: int | None = None,
    lock_root: str | Path | None = None,
) -> tuple[Visualization, VisualizationVersion]:
    """Publish a staged SVG and persist its immutable version row atomically.

    The file is linked into its final canonical path from inside the
    repository's per-visualization lock and short ``BEGIN IMMEDIATE``
    transaction, after the version row is flushed and before commit.  If the
    transaction rolls back, the newly published final file is unlinked.
    Staging is always cleaned up.
    """
    if not isinstance(staged, StagedRender):
        raise VisualizationPublicationError("staged must be a StagedRender")
    try:
        spec = _validate_staged_for_publish(staged)
        if not staged.staging_path.is_file():
            raise VisualizationPublicationError(
                f"staging artifact not found: {staged.staging_path}"
            )
        try:
            expected_staged_sha = normalize_sha256(staged.sha256)
        except VisualizationDataIntegrityError as exc:
            raise VisualizationPublicationError(str(exc)) from exc
        if expected_staged_sha is None:
            raise VisualizationPublicationError(
                "staged render sha256 is missing"
            )
        try:
            actual_staged_sha = _sha256_file(staged.staging_path)
        except OSError as exc:
            raise VisualizationPublicationError(
                f"unable to read staged artifact {staged.staging_path}: {exc}"
            ) from exc
        if actual_staged_sha != expected_staged_sha:
            raise VisualizationPublicationError(
                "staging artifact bytes do not match staged sha256"
            )

        def _verify_version(version: VisualizationVersion) -> None:
            if version.id != staged.version_id:
                raise VisualizationPublicationError(
                    f"persisted version id {version.id!r} does not match staged "
                    f"version id {staged.version_id!r}"
                )
            if version.version_number != staged.version_number:
                raise VisualizationPublicationError(
                    f"persisted version number {version.version_number} does not "
                    f"match staged version number {staged.version_number}"
                )
            if version.visualization_id != staged.visualization_id:
                raise VisualizationPublicationError(
                    f"persisted version visualization {version.visualization_id!r} "
                    f"does not match staged visualization {staged.visualization_id!r}"
                )

        def _publish_and_cleanup(version: VisualizationVersion) -> Callable[[], None]:
            _verify_version(version)
            _publish_file_exclusive(staged.staging_path, staged.final_path)
            return lambda: _cleanup_final_file(staged.final_path)

        def _initial_hook(
            visualization: Visualization, version: VisualizationVersion
        ) -> Callable[[], None]:
            if visualization.id != staged.visualization_id:
                raise VisualizationPublicationError(
                    f"persisted visualization id {visualization.id!r} does not "
                    f"match staged visualization {staged.visualization_id!r}"
                )
            return _publish_and_cleanup(version)

        def _version_hook(
            version: VisualizationVersion,
        ) -> Callable[[], None]:
            return _publish_and_cleanup(version)

        if staged.version_number == 1:
            if not isinstance(project_id, str) or not project_id.strip():
                raise VisualizationPublicationError(
                    "project_id is required for initial visualization publication"
                )
            visualization, version = versioning.create_visualization(
                db,
                project_id=project_id,
                spec=spec,
                operation=operation,
                user_request=user_request,
                renderer_metadata=dict(staged.metadata),
                output_artifact_refs=[staged.output_ref()],
                version_id=staged.version_id,
                lock_root=lock_root,
                pre_commit=_initial_hook,
            )
            return visualization, version

        version = versioning.create_version(
            db,
            visualization_id=staged.visualization_id,
            spec=spec,
            operation=operation,
            user_request=user_request,
            parent_version_id=staged.parent_version_id,
            expected_parent_version_id=expected_parent_version_id,
            expected_version_number=expected_version_number,
            renderer_metadata=dict(staged.metadata),
            output_artifact_refs=[staged.output_ref()],
            version_id=staged.version_id,
            pre_commit=_version_hook,
            lock_root=lock_root,
        )
        visualization = versioning.get_visualization(db, staged.visualization_id)
        return visualization, version
    finally:
        staged.cleanup_staging()


def _staging_entry_mtime(entry: Path) -> float:
    """Return the oldest mtime for a staging entry (directory or file)."""
    mtimes = [entry.stat().st_mtime]
    if entry.is_dir() and not entry.is_symlink():
        for dirpath, _dirnames, filenames in os.walk(entry):
            for name in filenames:
                try:
                    mtimes.append((Path(dirpath) / name).stat().st_mtime)
                except OSError:
                    continue
    return min(mtimes)


def reconcile_visualization_artifacts(
    db: Session,
    *,
    output_root: str | Path,
    stale_staging_seconds: float = 3600.0,
) -> ReconcileReport:
    """Clean stale staging/orphan files and report missing referenced artifacts.

    Version rows are only read, never mutated.
    """
    root = Path(output_root)
    vis_root = root / VISUALIZATIONS_DIRNAME
    staging_root = vis_root / STAGING_DIRNAME

    removed_staging_paths: list[str] = []
    removed_orphan_files: list[str] = []
    missing_referenced_files: list[dict[str, Any]] = []

    if staging_root.is_dir():
        now = time.time()
        try:
            entries = sorted(staging_root.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            try:
                mtime = _staging_entry_mtime(entry)
            except OSError:
                continue
            age = now - mtime
            if stale_staging_seconds > 0 and age < stale_staging_seconds:
                continue
            try:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            except OSError:
                continue
            removed_staging_paths.append(str(entry))

    referenced: dict[Path, list[dict[str, Any]]] = {}
    with db.no_autoflush:
        versions = (
            db.query(VisualizationVersion)
            .order_by(
                VisualizationVersion.visualization_id,
                VisualizationVersion.version_number,
                VisualizationVersion.id,
            )
            .all()
        )
    for version in versions:
        refs = version.output_artifact_refs_json or []
        if not isinstance(refs, list):
            continue
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            raw_path = ref.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            path = Path(raw_path)
            if not path.is_absolute():
                path = root / path
            try:
                resolved = path.resolve()
            except OSError:
                resolved = path
            referenced.setdefault(resolved, []).append(
                {
                    "visualization_id": version.visualization_id,
                    "version_id": version.id,
                    "path": str(resolved),
                }
            )

    if vis_root.is_dir():
        staging_resolved = staging_root.resolve()
        for dirpath, dirnames, filenames in os.walk(vis_root):
            current = Path(dirpath)
            try:
                current_resolved = current.resolve()
            except OSError:
                current_resolved = current
            if current_resolved == staging_resolved or current_resolved.is_relative_to(
                staging_resolved
            ):
                dirnames[:] = []
                continue
            if current == vis_root:
                dirnames[:] = [
                    name for name in dirnames if name != STAGING_DIRNAME
                ]
            dirnames.sort()
            for name in sorted(filenames):
                file_path = current / name
                try:
                    resolved_file = file_path.resolve()
                except OSError:
                    resolved_file = file_path
                if resolved_file in referenced:
                    continue
                try:
                    if not (file_path.is_file() or file_path.is_symlink()):
                        continue
                    file_path.unlink()
                except OSError:
                    continue
                removed_orphan_files.append(str(file_path))

    seen_missing: set[tuple[str, str]] = set()
    for resolved in sorted(referenced, key=str):
        try:
            if resolved.is_file():
                continue
        except OSError:
            pass
        for entry in referenced[resolved]:
            key = (entry["version_id"], entry["path"])
            if key in seen_missing:
                continue
            seen_missing.add(key)
            missing_referenced_files.append(dict(entry))
    missing_referenced_files.sort(
        key=lambda item: (
            item["visualization_id"],
            item["version_id"],
            item["path"],
        )
    )

    return ReconcileReport(
        removed_staging_paths=removed_staging_paths,
        removed_orphan_files=removed_orphan_files,
        missing_referenced_files=missing_referenced_files,
    )


def _find_recorded_svg_ref(version: VisualizationVersion) -> tuple[Path, str]:
    refs = version.output_artifact_refs_json or []
    if not isinstance(refs, list):
        refs = []
    selected: dict[str, Any] | None = None
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        raw_path = ref.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        fmt = str(ref.get("format") or "").strip().lower()
        if fmt == "svg" or raw_path.lower().endswith(".svg"):
            selected = ref
            break
    if selected is None:
        raise VisualizationArtifactIntegrityError(
            f"version {version.id!r} has no recorded SVG artifact reference"
        )
    raw_path = selected["path"]
    raw_sha = selected.get("sha256")
    if raw_sha is None:
        raw_sha = selected.get("content_hash")
    try:
        recorded_sha = normalize_sha256(raw_sha)
    except VisualizationDataIntegrityError as exc:
        raise VisualizationArtifactIntegrityError(str(exc)) from exc
    if recorded_sha is None:
        raise VisualizationArtifactIntegrityError(
            f"version {version.id!r} SVG artifact reference has no sha256"
        )
    return Path(raw_path), recorded_sha


def _replay_extra_metadata(
    version: VisualizationVersion,
    *,
    chart_type: str,
) -> dict[str, Any] | None:
    """Reconstruct deterministic non-core extra metadata recorded at publication."""
    recorded = version.renderer_metadata_json
    if not isinstance(recorded, dict):
        return None
    excluded = set(_required_metadata_keys(chart_type))
    extra = {
        key: value
        for key, value in recorded.items()
        if key not in excluded
    }
    return extra or None


def regenerate_version_artifact(
    db: Session,
    *,
    version_id: str,
    store_root: str | Path,
    output_root: str | Path,
    allowed_roots: Sequence[str | Path] | None = None,
) -> Path:
    """Re-derive and restore a missing/corrupt canonical render artifact.

    The deterministic re-render must reproduce the recorded SHA-256 exactly;
    otherwise :class:`VisualizationArtifactIntegrityError` is raised without
    overwriting anything.  Version rows are never modified.
    """
    version = versioning.get_version(db, version_id)
    visualization = versioning.get_visualization(db, version.visualization_id)
    try:
        spec = versioning.version_spec(version)
    except VisualizationSpecError as exc:
        raise VisualizationDataIntegrityError(
            f"version {version.id!r} has an invalid stored spec: {exc}"
        ) from exc
    if spec.visualization_id != visualization.id:
        raise VisualizationArtifactIntegrityError(
            f"version spec visualization_id {spec.visualization_id!r} does not "
            f"match visualization {visualization.id!r}"
        )
    if spec.chart_type != visualization.chart_type:
        raise VisualizationArtifactIntegrityError(
            f"version spec chart_type {spec.chart_type!r} does not match "
            f"visualization chart_type {visualization.chart_type!r}"
        )

    recorded_path_raw, recorded_sha = _find_recorded_svg_ref(version)
    if not recorded_path_raw.is_absolute():
        recorded_path_raw = Path(output_root) / recorded_path_raw
    try:
        recorded_path = recorded_path_raw.resolve()
    except OSError as exc:
        raise VisualizationArtifactIntegrityError(
            f"unable to resolve recorded artifact path {recorded_path_raw}: {exc}"
        ) from exc

    validated = service.load_and_validate_visualization_source(
        db,
        project_id=visualization.project_id,
        chart_type=spec.chart_type,
        analysis_result_id=visualization.analysis_result_id,
        data_ref=spec.data_ref,
        store_root=store_root,
        allowed_roots=allowed_roots,
    )
    try:
        registration = get_chart_registration(spec.chart_type)
    except VisualizationError:
        raise
    issues = registration.adapter.validate(validated, spec)
    if issues:
        raise VisualizationDataIntegrityError(
            "source data is invalid for artifact regeneration: "
            + "; ".join(str(issue) for issue in issues)
        )
    data = registration.adapter.load(validated, spec)

    staged = _render_staging(
        output_root=output_root,
        spec=spec,
        data=data,
        registration=registration,
        version_id=version.id,
        version_number=version.version_number,
        parent_version_id=version.parent_version_id,
        extra_metadata=_replay_extra_metadata(
            version, chart_type=spec.chart_type
        ),
        check_final_exists=False,
    )
    try:
        if staged.sha256 != recorded_sha:
            raise VisualizationArtifactIntegrityError(
                f"deterministic re-render hash {staged.sha256} for version "
                f"{version.id!r} does not match recorded hash {recorded_sha}"
            )
        if recorded_path.is_file():
            try:
                actual_sha = _sha256_file(recorded_path)
            except OSError as exc:
                raise VisualizationArtifactIntegrityError(
                    f"unable to read canonical artifact {recorded_path}: {exc}"
                ) from exc
            if actual_sha == recorded_sha:
                return recorded_path
        elif recorded_path.exists():
            raise VisualizationArtifactIntegrityError(
                f"canonical artifact path is not a regular file: {recorded_path}"
            )
        try:
            staged_bytes = staged.staging_path.read_bytes()
        except OSError as exc:
            raise VisualizationPublicationError(
                f"unable to read staged artifact {staged.staging_path}: {exc}"
            ) from exc
        if _sha256_bytes(staged_bytes) != recorded_sha:
            raise VisualizationArtifactIntegrityError(
                "staged artifact bytes no longer match recorded hash"
            )
        try:
            _atomic_write_bytes(recorded_path, staged_bytes)
        except OSError as exc:
            raise VisualizationPublicationError(
                f"unable to restore canonical artifact {recorded_path}: {exc}"
            ) from exc
        return recorded_path
    finally:
        staged.cleanup_staging()


__all__ = [
    "STAGING_DIRNAME",
    "VISUALIZATIONS_DIRNAME",
    "ReconcileReport",
    "StagedRender",
    "canonical_artifact_path",
    "publish_staged_version",
    "reconcile_visualization_artifacts",
    "regenerate_version_artifact",
    "render_to_staging",
]
