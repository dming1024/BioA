"""Visualization ownership/integrity validation and initial publication (WP2-A).

The service layer validates that a visualization request references data owned
by the requested project, that the backing artifact bytes match their recorded
SHA-256 digests, and that rendering/publication succeeds before any immutable
visualization rows are persisted.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from pydantic import ValidationError
from sqlalchemy.orm import Session

from bioa.db.models import Project, Visualization, VisualizationVersion
from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import AnalysisResult, ArtifactRecord
from bioa.visualization import versioning
from bioa.visualization.errors import (
    VisualizationChartTypeMismatchError,
    VisualizationDataIntegrityError,
    VisualizationOwnershipError,
    VisualizationStaleError,
    VisualizationValidationError,
)
from bioa.visualization.models import (
    VisualizationDataRef,
    VisualizationSpec,
    new_version_id,
    new_visualization_id,
)
from bioa.visualization.validators import (
    VisualizationSpecError,
    normalize_sha256,
    validate_visualization_spec,
)

_SHA256_PREFIX = "sha256:"
_HASH_CHUNK_SIZE = 1 << 20


@dataclass(frozen=True)
class ValidatedResultArtifact:
    result: AnalysisResult
    artifact: ArtifactRecord
    artifact_path: Path
    sha256: str


@dataclass(frozen=True)
class PublicationRequest:
    visualization_id: str
    version_id: str
    version_number: int
    parent_version_id: str | None
    spec: VisualizationSpec
    operation: str
    user_request: str | None


@dataclass(frozen=True)
class PublishedArtifacts:
    renderer_metadata: dict[str, Any] = field(default_factory=dict)
    output_artifact_refs: list[dict[str, Any]] = field(default_factory=list)


Publisher = Callable[[PublicationRequest], PublishedArtifacts]


def _coerce_data_ref(
    data_ref: VisualizationDataRef | dict[str, Any],
) -> VisualizationDataRef:
    if isinstance(data_ref, VisualizationDataRef):
        return data_ref
    if isinstance(data_ref, dict):
        try:
            return VisualizationDataRef.model_validate(data_ref)
        except ValidationError as exc:
            raise VisualizationValidationError(f"invalid data_ref: {exc}") from exc
    raise VisualizationValidationError(
        "data_ref must be VisualizationDataRef or dict, "
        f"got {type(data_ref).__name__}"
    )


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(_HASH_CHUNK_SIZE), b""):
                hasher.update(chunk)
    except OSError as exc:
        raise VisualizationDataIntegrityError(
            f"unable to read artifact file {path}: {exc}"
        ) from exc
    return _SHA256_PREFIX + hasher.hexdigest()


def _infer_analysis_result_id(
    *,
    store_root: str | Path,
    data_ref: VisualizationDataRef | dict[str, Any],
) -> str:
    """Resolve the result owning ``data_ref.artifact_id`` when not supplied."""
    ref = _coerce_data_ref(data_ref)
    store = ArtifactStore(store_root)
    try:
        artifact = store.get_artifact(ref.artifact_id)
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        raise VisualizationDataIntegrityError(
            f"unable to read artifact metadata for {ref.artifact_id!r} from "
            f"result store {store_root}: {exc}"
        ) from exc
    if artifact is not None and artifact.parent_result_id:
        try:
            result = store.load_result(artifact.parent_result_id)
        except (OSError, ValueError, TypeError, AttributeError):
            result = None
        if result is not None and any(
            art.artifact_id == ref.artifact_id for art in result.artifacts
        ):
            return result.result_id
    candidates: list[str] = []
    results_dir = store.results_dir
    if results_dir.is_dir():
        for path in sorted(results_dir.glob("*.json")):
            try:
                result = AnalysisResult.load(path)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            if any(art.artifact_id == ref.artifact_id for art in result.artifacts):
                candidates.append(result.result_id)
    unique = sorted(set(candidates))
    if not unique:
        raise VisualizationOwnershipError(
            f"artifact {ref.artifact_id!r} not found in result store {store_root}"
        )
    if len(unique) > 1:
        raise VisualizationOwnershipError(
            f"artifact {ref.artifact_id!r} matches multiple analysis results: {unique}"
        )
    return unique[0]


def _allowed_artifact_roots(
    *,
    store_root: str | Path,
    project: Project,
    allowed_roots: Sequence[str | Path] | None,
) -> tuple[Path, ...]:
    roots: list[Path] = [Path(store_root).resolve()]
    data_root = getattr(project, "data_root", None)
    if data_root is not None and str(data_root).strip():
        roots.append(Path(data_root).resolve())
    if allowed_roots is not None:
        for root in allowed_roots:
            roots.append(Path(root).resolve())
    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return tuple(unique)


def load_and_validate_result_artifact(
    db: Session,
    *,
    project_id: str,
    analysis_result_id: str,
    data_ref: VisualizationDataRef | dict[str, Any],
    store_root: str | Path,
    allowed_roots: Sequence[str | Path] | None = None,
) -> ValidatedResultArtifact:
    """Load a result artifact and verify ownership plus content integrity."""
    project = db.get(Project, project_id)
    if project is None:
        raise VisualizationOwnershipError(f"project not found: {project_id}")
    ref = _coerce_data_ref(data_ref)
    store = ArtifactStore(store_root)
    try:
        result = store.load_result(analysis_result_id)
    except FileNotFoundError as exc:
        raise VisualizationOwnershipError(
            f"analysis result not found: {analysis_result_id}"
        ) from exc
    except (OSError, ValueError) as exc:
        raise VisualizationDataIntegrityError(
            f"unable to load analysis result {analysis_result_id}: {exc}"
        ) from exc
    if result.project_id and result.project_id != project_id:
        raise VisualizationOwnershipError(
            f"analysis result {analysis_result_id!r} belongs to project "
            f"{result.project_id!r}, not {project_id!r}"
        )
    artifact = next(
        (art for art in result.artifacts if art.artifact_id == ref.artifact_id),
        None,
    )
    if artifact is None:
        raise VisualizationOwnershipError(
            f"artifact {ref.artifact_id!r} does not belong to analysis result "
            f"{analysis_result_id!r}"
        )
    artifact_path = Path(artifact.file_path)
    try:
        resolved_artifact_path = artifact_path.resolve()
    except OSError as exc:
        raise VisualizationDataIntegrityError(
            f"unable to resolve artifact file path {artifact_path}: {exc}"
        ) from exc
    roots = _allowed_artifact_roots(
        store_root=store_root,
        project=project,
        allowed_roots=allowed_roots,
    )
    if not any(resolved_artifact_path.is_relative_to(root) for root in roots):
        raise VisualizationOwnershipError(
            f"artifact {artifact.artifact_id!r} file path {artifact_path} is "
            "outside the allowed project roots"
        )
    if not resolved_artifact_path.is_file():
        raise VisualizationDataIntegrityError(
            f"artifact {artifact.artifact_id!r} file is missing or not a regular "
            f"file: {artifact_path}"
        )
    actual = _file_sha256(artifact_path)
    recorded = normalize_sha256(artifact.checksum)
    ref_hash = normalize_sha256(ref.content_hash)
    if recorded is None and ref_hash is None:
        raise VisualizationDataIntegrityError(
            f"artifact {artifact.artifact_id!r} has no recorded checksum and "
            "data_ref.content_hash is missing"
        )
    if recorded is not None and recorded != actual:
        raise VisualizationDataIntegrityError(
            f"artifact {artifact.artifact_id!r} checksum mismatch: recorded "
            f"{recorded}, actual {actual}"
        )
    if ref_hash is not None and ref_hash != actual:
        raise VisualizationStaleError(
            f"data_ref.content_hash {ref_hash} does not match artifact "
            f"{artifact.artifact_id!r} actual sha256 {actual}"
        )
    return ValidatedResultArtifact(
        result=result,
        artifact=artifact,
        artifact_path=artifact_path,
        sha256=actual,
    )


def _parse_spec(spec: VisualizationSpec | dict[str, Any]) -> VisualizationSpec:
    try:
        return validate_visualization_spec(spec)
    except VisualizationSpecError as exc:
        raise VisualizationValidationError(str(exc)) from exc


def _build_default_spec(
    *,
    chart_type: str,
    analysis_result_id: str,
    validated: ValidatedResultArtifact,
) -> VisualizationSpec:
    try:
        return VisualizationSpec(
            visualization_id=new_visualization_id(),
            analysis_result_id=analysis_result_id,
            chart_type=chart_type,
            data_ref=VisualizationDataRef(
                artifact_id=validated.artifact.artifact_id,
                content_hash=validated.sha256,
                name=validated.artifact.name,
            ),
        )
    except ValidationError as exc:
        raise VisualizationValidationError(
            f"invalid VisualizationSpec: {exc}"
        ) from exc


def _prepare_spec(
    *,
    spec: VisualizationSpec | dict[str, Any],
    chart_type: str,
    analysis_result_id: str,
    validated: ValidatedResultArtifact,
) -> VisualizationSpec:
    parsed = _parse_spec(spec)
    if parsed.chart_type != chart_type:
        raise VisualizationChartTypeMismatchError(
            f"chart_type mismatch: requested {chart_type!r}, "
            f"spec has {parsed.chart_type!r}"
        )
    if parsed.analysis_result_id != analysis_result_id:
        raise VisualizationValidationError(
            f"spec analysis_result_id {parsed.analysis_result_id!r} does not match "
            f"analysis result {analysis_result_id!r}"
        )
    if parsed.data_ref.artifact_id != validated.artifact.artifact_id:
        raise VisualizationValidationError(
            f"spec data_ref.artifact_id {parsed.data_ref.artifact_id!r} does not "
            f"match artifact {validated.artifact.artifact_id!r}"
        )
    declared_hash = normalize_sha256(parsed.data_ref.content_hash)
    if declared_hash is None:
        canonical_hash = validated.sha256
    elif declared_hash != validated.sha256:
        raise VisualizationStaleError(
            f"spec data_ref.content_hash {declared_hash} does not match artifact "
            f"actual sha256 {validated.sha256}"
        )
    else:
        canonical_hash = declared_hash
    if parsed.data_ref.content_hash != canonical_hash:
        copied = parsed.model_copy(deep=True)
        copied.data_ref = copied.data_ref.model_copy(
            update={"content_hash": canonical_hash}
        )
        return copied
    return parsed


def _validate_published(result: Any) -> PublishedArtifacts:
    if not isinstance(result, PublishedArtifacts):
        raise VisualizationValidationError(
            "publisher must return PublishedArtifacts, "
            f"got {type(result).__name__}"
        )
    if not isinstance(result.renderer_metadata, dict):
        raise VisualizationValidationError(
            "PublishedArtifacts.renderer_metadata must be a dict"
        )
    if not isinstance(result.output_artifact_refs, list) or not all(
        isinstance(item, dict) for item in result.output_artifact_refs
    ):
        raise VisualizationValidationError(
            "PublishedArtifacts.output_artifact_refs must be a list of dicts"
        )
    return result


def create_initial_visualization(
    db: Session,
    *,
    project_id: str,
    store_root: str | Path,
    chart_type: str,
    data_ref: VisualizationDataRef | dict[str, Any],
    publisher: Publisher,
    spec: VisualizationSpec | dict[str, Any] | None = None,
    analysis_result_id: str | None = None,
    user_request: str | None = None,
    lock_root: str | Path | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
) -> tuple[Visualization, VisualizationVersion]:
    """Validate, publish via ``publisher``, then persist visualization v1.

    The publisher runs before any database write.  If it raises, the exception
    propagates unchanged and no rows are created.  Only after it returns valid
    :class:`PublishedArtifacts` is the immutable v1 persisted, using the same
    pre-generated ``version_id`` that was passed to the publisher.
    """
    if analysis_result_id is not None:
        if not isinstance(analysis_result_id, str) or not analysis_result_id.strip():
            raise VisualizationValidationError(
                "analysis_result_id must be a non-empty string when provided"
            )
        resolved_result_id = analysis_result_id
    else:
        resolved_result_id = _infer_analysis_result_id(
            store_root=store_root,
            data_ref=data_ref,
        )

    validated = load_and_validate_result_artifact(
        db,
        project_id=project_id,
        analysis_result_id=resolved_result_id,
        data_ref=data_ref,
        store_root=store_root,
        allowed_roots=allowed_roots,
    )

    if spec is None:
        prepared_spec = _build_default_spec(
            chart_type=chart_type,
            analysis_result_id=resolved_result_id,
            validated=validated,
        )
    else:
        prepared_spec = _prepare_spec(
            spec=spec,
            chart_type=chart_type,
            analysis_result_id=resolved_result_id,
            validated=validated,
        )

    request = PublicationRequest(
        visualization_id=prepared_spec.visualization_id,
        version_id=new_version_id(),
        version_number=1,
        parent_version_id=None,
        spec=prepared_spec,
        operation="CREATE",
        user_request=user_request,
    )
    published = _validate_published(publisher(request))

    visualization, version = versioning.create_visualization(
        db,
        project_id=project_id,
        spec=prepared_spec,
        operation=request.operation,
        user_request=request.user_request,
        renderer_metadata=dict(published.renderer_metadata),
        output_artifact_refs=[
            dict(item) for item in published.output_artifact_refs
        ],
        version_id=request.version_id,
        lock_root=lock_root,
    )
    return visualization, version
