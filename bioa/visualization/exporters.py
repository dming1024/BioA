"""Independent visualization export copies (WP2-C1 Task 5).

Exports are read-only with respect to visualization versions and canonical
render artifacts: the target version's recorded canonical SVG is verified by
SHA-256 (regenerated deterministically when missing or corrupt) and copied to
``out_dir``.  Non-SVG formats are converted from that canonical SVG through the
existing :class:`bioa.presentation.renderer_registry.FigureArtifact` exporter.
Exported files are independent copies; export never creates or mutates
``visualizations`` / ``visualization_versions`` rows.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from bioa.presentation import renderer_registry
from bioa.visualization import publication, versioning
from bioa.visualization.errors import (
    VisualizationArtifactIntegrityError,
    VisualizationDataIntegrityError,
    VisualizationError,
    VisualizationNotFoundError,
    VisualizationPublicationError,
    VisualizationValidationError,
)
from bioa.visualization.registry import get_chart_registration
from bioa.visualization.validators import (
    VisualizationSpecError,
    normalize_sha256,
)

EXPORT_FORMATS = ("svg", "png", "pdf", "tiff")

_SHA256_PREFIX = "sha256:"
_METADATA_COMMENT_PREFIX = "<!-- bioa-metadata: "
_METADATA_COMMENT_SUFFIX = " -->"


@dataclass(frozen=True)
class ExportResult:
    """Result of exporting one visualization version to independent copies."""

    visualization_id: str
    version_id: str
    version_number: int
    analysis_result_id: str
    formats: dict[str, str]
    metadata: dict[str, Any]


def _sha256_bytes(data: bytes) -> str:
    return _SHA256_PREFIX + hashlib.sha256(data).hexdigest()


def _safe_visualization_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise VisualizationValidationError(
            "visualization_id must be a non-empty string"
        )
    if "/" in value or "\\" in value or value in {".", ".."}:
        raise VisualizationValidationError(
            f"invalid visualization_id for export: {value!r}"
        )
    return value


def _normalize_formats(formats: Any) -> list[str]:
    if formats is None or isinstance(formats, bytes):
        raise VisualizationValidationError(
            "formats must be a non-empty sequence of format names"
        )
    if isinstance(formats, str):
        raw_formats = [formats]
    else:
        try:
            raw_formats = list(formats)
        except TypeError as exc:
            raise VisualizationValidationError(
                "formats must be a non-empty sequence of format names"
            ) from exc
    if not raw_formats:
        raise VisualizationValidationError("formats must not be empty")
    normalized: list[str] = []
    for raw in raw_formats:
        if not isinstance(raw, str):
            raise VisualizationValidationError(
                f"export format must be a string, got {type(raw).__name__}"
            )
        fmt = raw.strip().lower().lstrip(".")
        if not fmt:
            raise VisualizationValidationError(
                "export format must be a non-empty string"
            )
        if fmt not in EXPORT_FORMATS:
            raise VisualizationValidationError(
                f"unsupported export format {raw!r}; supported formats: "
                + ", ".join(EXPORT_FORMATS)
            )
        if fmt not in normalized:
            normalized.append(fmt)
    return normalized


def _resolve_version(
    db: Session,
    *,
    visualization,
    version_id_or_number: str | int | None,
):
    visualization_id = visualization.id
    if version_id_or_number is None:
        return versioning.get_current_version(db, visualization_id)
    if isinstance(version_id_or_number, bool):
        raise VisualizationValidationError(
            "version_id_or_number must be a version id or version number"
        )
    if isinstance(version_id_or_number, int):
        target = next(
            (
                version
                for version in versioning.list_versions(db, visualization_id)
                if version.version_number == version_id_or_number
            ),
            None,
        )
        if target is None:
            raise VisualizationValidationError(
                f"version number {version_id_or_number} does not belong to "
                f"visualization {visualization_id!r}"
            )
        return target
    if isinstance(version_id_or_number, str):
        if not version_id_or_number:
            raise VisualizationValidationError(
                f"version {version_id_or_number!r} does not belong to "
                f"visualization {visualization_id!r}"
            )
        try:
            target = versioning.get_version(db, version_id_or_number)
        except VisualizationNotFoundError as exc:
            raise VisualizationValidationError(
                f"version {version_id_or_number!r} does not belong to "
                f"visualization {visualization_id!r}"
            ) from exc
        if target.visualization_id != visualization_id:
            raise VisualizationValidationError(
                f"version {version_id_or_number!r} does not belong to "
                f"visualization {visualization_id!r}"
            )
        return target
    raise VisualizationValidationError(
        "version_id_or_number must be a version id or version number"
    )


def _find_recorded_svg_ref(version) -> tuple[Path, str, str | None]:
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
    raw_renderer = selected.get("renderer")
    ref_renderer = (
        raw_renderer.strip()
        if isinstance(raw_renderer, str) and raw_renderer.strip()
        else None
    )
    return Path(raw_path), recorded_sha, ref_renderer


def _recorded_artifact_path(
    version, *, output_root: str | Path
) -> tuple[Path, str, str | None]:
    raw_path, recorded_sha, ref_renderer = _find_recorded_svg_ref(version)
    if not raw_path.is_absolute():
        raw_path = Path(output_root) / raw_path
    try:
        resolved = raw_path.resolve()
    except OSError as exc:
        raise VisualizationArtifactIntegrityError(
            f"unable to resolve recorded artifact path {raw_path}: {exc}"
        ) from exc
    return resolved, recorded_sha, ref_renderer


def _read_verified_canonical_svg(
    db: Session,
    *,
    version,
    store_root: str | Path,
    output_root: str | Path,
    allowed_roots: Sequence[str | Path] | None,
) -> tuple[Path, bytes, str, str | None]:
    recorded_path, recorded_sha, ref_renderer = _recorded_artifact_path(
        version, output_root=output_root
    )

    def _read_matching() -> bytes | None:
        try:
            if not recorded_path.is_file():
                return None
            data = recorded_path.read_bytes()
        except OSError:
            return None
        if _sha256_bytes(data) != recorded_sha:
            return None
        return data

    data = _read_matching()
    if data is None:
        publication.regenerate_version_artifact(
            db,
            version_id=version.id,
            store_root=store_root,
            output_root=output_root,
            allowed_roots=allowed_roots,
        )
        data = _read_matching()
        if data is None:
            raise VisualizationArtifactIntegrityError(
                f"canonical SVG artifact {recorded_path} has no verifiable bytes "
                f"matching recorded sha256 {recorded_sha}"
            )
    return recorded_path, data, recorded_sha, ref_renderer


def _extract_embedded_metadata(svg_text: str) -> dict[str, Any] | None:
    start = svg_text.find(_METADATA_COMMENT_PREFIX)
    if start < 0:
        return None
    start += len(_METADATA_COMMENT_PREFIX)
    end = svg_text.find(_METADATA_COMMENT_SUFFIX, start)
    if end < 0:
        raise VisualizationArtifactIntegrityError(
            "embedded SVG metadata comment is truncated"
        )
    raw = svg_text[start:end].strip()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise VisualizationArtifactIntegrityError(
            f"embedded SVG metadata is not valid JSON: {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise VisualizationArtifactIntegrityError(
            "embedded SVG metadata must be a JSON object"
        )
    return parsed


def _verify_embedded_metadata(
    embedded: dict[str, Any],
    *,
    visualization_id: str,
    version_id: str,
    version_number: int,
    analysis_result_id: str,
    spec_schema_version: str,
) -> None:
    if embedded.get("visualization_id") != visualization_id:
        raise VisualizationArtifactIntegrityError(
            "embedded SVG metadata visualization_id does not match version"
        )
    if embedded.get("analysis_result_id") != analysis_result_id:
        raise VisualizationArtifactIntegrityError(
            "embedded SVG metadata analysis_result_id does not match version"
        )
    embedded_version_id = embedded.get(
        "visualization_version_id", embedded.get("version_id")
    )
    if embedded_version_id != version_id:
        raise VisualizationArtifactIntegrityError(
            "embedded SVG metadata version id does not match version"
        )
    embedded_version_number = embedded.get(
        "visualization_version_number", embedded.get("version_number")
    )
    if (
        not isinstance(embedded_version_number, int)
        or isinstance(embedded_version_number, bool)
        or embedded_version_number != version_number
    ):
        raise VisualizationArtifactIntegrityError(
            "embedded SVG metadata version number does not match version"
        )
    if "spec_schema_version" in embedded:
        if embedded.get("spec_schema_version") != spec_schema_version:
            raise VisualizationArtifactIntegrityError(
                "embedded SVG metadata spec_schema_version does not match version"
            )


def _resolve_renderer_and_adapter(
    *,
    spec,
    metadata: dict[str, Any],
    ref_renderer: str | None,
) -> tuple[str, str]:
    renderer_name = metadata.get("renderer") or ref_renderer
    adapter_version = metadata.get("adapter_version")
    renderer_ok = isinstance(renderer_name, str) and bool(renderer_name.strip())
    adapter_ok = (
        isinstance(adapter_version, str) and bool(adapter_version.strip())
    )
    if not renderer_ok or not adapter_ok:
        try:
            registration = get_chart_registration(spec.chart_type)
        except VisualizationError as exc:
            raise VisualizationPublicationError(
                f"cannot resolve chart registration for {spec.chart_type!r}: {exc}"
            ) from exc
        if not renderer_ok:
            renderer_name = registration.renderer_name
        if not adapter_ok:
            adapter_version = registration.adapter_version
    if not isinstance(renderer_name, str) or not renderer_name.strip():
        raise VisualizationPublicationError("export metadata renderer is missing")
    if not isinstance(adapter_version, str) or not adapter_version.strip():
        raise VisualizationPublicationError(
            "export metadata adapter_version is missing"
        )
    return renderer_name.strip(), adapter_version.strip()


def _build_export_metadata(
    *,
    visualization_id: str,
    version,
    spec,
    embedded: dict[str, Any] | None,
    ref_renderer: str | None,
) -> tuple[dict[str, Any], str]:
    recorded = version.renderer_metadata_json
    if isinstance(recorded, dict):
        metadata = copy.deepcopy(recorded)
    elif isinstance(embedded, dict):
        metadata = copy.deepcopy(embedded)
    else:
        metadata = {}
    renderer_name, adapter_version = _resolve_renderer_and_adapter(
        spec=spec, metadata=metadata, ref_renderer=ref_renderer
    )
    metadata.update(
        {
            "analysis_result_id": spec.analysis_result_id,
            "visualization_id": visualization_id,
            "version_id": version.id,
            "version_number": version.version_number,
            "spec_schema_version": spec.schema_version,
            "adapter_version": adapter_version,
            "renderer": renderer_name,
            "analysis_rerun": False,
        }
    )
    return metadata, renderer_name


def _write_staging_bytes(path: Path, data: bytes) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise VisualizationPublicationError(
            f"unable to write export file {path}: {exc}"
        ) from exc


def _export_copies(
    *,
    out_dir: str | Path,
    stem: str,
    svg_bytes: bytes,
    svg_text: str,
    renderer_name: str,
    metadata: dict[str, Any],
    formats: Sequence[str],
    visualization_id: str,
    version_number: int,
) -> dict[str, str]:
    out = Path(out_dir)
    try:
        out.mkdir(parents=True, exist_ok=True)
        resolved_out = out.resolve()
    except OSError as exc:
        raise VisualizationPublicationError(
            f"unable to create export directory {out_dir}: {exc}"
        ) from exc

    staging_dir: Path | None = None
    moved: list[Path] = []
    preexisting: dict[Path, bool] = {}
    try:
        try:
            staging_dir = Path(
                tempfile.mkdtemp(prefix=f".{stem}.", dir=str(resolved_out))
            )
        except OSError as exc:
            raise VisualizationPublicationError(
                f"unable to prepare export staging in {resolved_out}: {exc}"
            ) from exc
        staging_resolved = staging_dir.resolve()

        staged_svg = staging_dir / f"{stem}.svg"
        _write_staging_bytes(staged_svg, svg_bytes)
        staged_paths: dict[str, Path] = {"svg": staged_svg}

        non_svg_formats = [fmt for fmt in formats if fmt != "svg"]
        if non_svg_formats:
            try:
                figure = renderer_registry.FigureArtifact(
                    renderer=renderer_name,
                    svg=svg_text,
                    metadata=dict(metadata),
                )
                exported = figure.export(
                    staging_dir, name=stem, formats=list(non_svg_formats)
                )
            except VisualizationPublicationError:
                raise
            except Exception as exc:
                raise VisualizationPublicationError(
                    f"failed to export visualization {visualization_id!r} v"
                    f"{version_number} to formats {non_svg_formats}: {exc}"
                ) from exc
            if not isinstance(exported, dict):
                raise VisualizationPublicationError(
                    "FigureArtifact.export returned an invalid result"
                )
            for fmt in non_svg_formats:
                raw_path = exported.get(fmt)
                if not isinstance(raw_path, str) or not raw_path:
                    raise VisualizationPublicationError(
                        f"converter did not produce {fmt!r} export for {stem!r}"
                    )
                candidate = Path(raw_path)
                if not candidate.is_absolute():
                    candidate = staging_dir / candidate
                try:
                    candidate_resolved = candidate.resolve()
                    candidate_resolved.relative_to(staging_resolved)
                except (OSError, ValueError) as exc:
                    raise VisualizationPublicationError(
                        f"converter produced {fmt!r} output outside export "
                        f"staging: {raw_path}"
                    ) from exc
                if not candidate_resolved.is_file():
                    raise VisualizationPublicationError(
                        f"exported {fmt!r} file was not created: {raw_path}"
                    )
                staged_paths[fmt] = candidate_resolved

        # Restore exact canonical bytes after FigureArtifact.export wrote SVG.
        _write_staging_bytes(staged_svg, svg_bytes)

        result: dict[str, str] = {}
        for fmt in formats:
            src = staged_paths[fmt]
            target = resolved_out / f"{stem}.{fmt}"
            preexisting[target] = target.exists() or target.is_symlink()
            try:
                os.replace(src, target)
            except OSError as exc:
                raise VisualizationPublicationError(
                    f"unable to place exported {fmt} file at {target}: {exc}"
                ) from exc
            moved.append(target)
            result[fmt] = str(target.resolve())
        return result
    except BaseException:
        for target in moved:
            if not preexisting.get(target, False):
                try:
                    target.unlink()
                except OSError:
                    pass
        raise
    finally:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)


def export_visualization(
    db: Session,
    *,
    visualization_id: str,
    out_dir: str | Path,
    store_root: str | Path,
    output_root: str | Path,
    version_id_or_number: str | int | None = None,
    formats: Sequence[str] = ("svg",),
    allowed_roots: Sequence[str | Path] | None = None,
    lock_root: str | Path | None = None,
) -> ExportResult:
    """Export independent copies of one visualization version to ``out_dir``.

    ``version_id_or_number`` selects a version by number/id; ``None`` selects
    the visualization's current version.  The canonical SVG is hash-verified
    against the version's recorded artifact reference and deterministically
    regenerated if missing or corrupt.  Version rows are never modified and no
    new rows are created.
    """
    normalized_formats = _normalize_formats(formats)
    visualization = versioning.get_visualization(db, visualization_id)
    safe_id = _safe_visualization_id(visualization.id)

    with versioning.visualization_write_lock(safe_id, lock_root):
        version = _resolve_version(
            db,
            visualization=visualization,
            version_id_or_number=version_id_or_number,
        )
        try:
            spec = versioning.version_spec(version)
        except VisualizationSpecError as exc:
            raise VisualizationDataIntegrityError(
                f"version {version.id!r} has an invalid stored spec: {exc}"
            ) from exc
        if spec.visualization_id != visualization.id:
            raise VisualizationArtifactIntegrityError(
                f"version spec visualization_id {spec.visualization_id!r} does "
                f"not match visualization {visualization.id!r}"
            )

        (
            _canonical_path,
            svg_bytes,
            _recorded_sha,
            ref_renderer,
        ) = _read_verified_canonical_svg(
            db,
            version=version,
            store_root=store_root,
            output_root=output_root,
            allowed_roots=allowed_roots,
        )
        try:
            svg_text = svg_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise VisualizationArtifactIntegrityError(
                f"canonical SVG artifact for version {version.id!r} is not "
                "valid UTF-8"
            ) from exc
        embedded = _extract_embedded_metadata(svg_text)
        if embedded is not None:
            _verify_embedded_metadata(
                embedded,
                visualization_id=visualization.id,
                version_id=version.id,
                version_number=version.version_number,
                analysis_result_id=spec.analysis_result_id,
                spec_schema_version=spec.schema_version,
            )
        metadata, renderer_name = _build_export_metadata(
            visualization_id=visualization.id,
            version=version,
            spec=spec,
            embedded=embedded,
            ref_renderer=ref_renderer,
        )
        version_id = version.id
        version_number = version.version_number
        analysis_result_id = spec.analysis_result_id

    if not isinstance(version_number, int) or version_number < 1:
        raise VisualizationPublicationError(
            f"invalid version number for export: {version_number!r}"
        )
    stem = f"{safe_id}_v{version_number}"
    exported_formats = _export_copies(
        out_dir=out_dir,
        stem=stem,
        svg_bytes=svg_bytes,
        svg_text=svg_text,
        renderer_name=renderer_name,
        metadata=metadata,
        formats=normalized_formats,
        visualization_id=safe_id,
        version_number=version_number,
    )
    return ExportResult(
        visualization_id=safe_id,
        version_id=version_id,
        version_number=version_number,
        analysis_result_id=analysis_result_id,
        formats=exported_formats,
        metadata=copy.deepcopy(metadata),
    )


__all__ = ["EXPORT_FORMATS", "ExportResult", "export_visualization"]
