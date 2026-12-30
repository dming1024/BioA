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
from bioa.visualization.data import VisualizationData
from bioa.visualization.errors import (
    VisualizationChartTypeMismatchError,
    VisualizationDataIntegrityError,
    VisualizationNotFoundError,
    VisualizationOwnershipError,
    VisualizationPatchError,
    VisualizationStaleError,
    VisualizationValidationError,
)
from bioa.visualization.intent import (
    VisualizationIntent,
    apply_intent,
    validate_intent,
)
from bioa.visualization.models import (
    VisualizationDataRef,
    VisualizationSpec,
    new_version_id,
    new_visualization_id,
)
from bioa.visualization.registry import ChartRegistration, get_chart_registration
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


def _resolve_result_id(
    *,
    analysis_result_id: str | None,
    store_root: str | Path,
    data_ref: VisualizationDataRef | dict[str, Any],
) -> str:
    if analysis_result_id is not None:
        if not isinstance(analysis_result_id, str) or not analysis_result_id.strip():
            raise VisualizationValidationError(
                "analysis_result_id must be a non-empty string when provided"
            )
        return analysis_result_id
    return _infer_analysis_result_id(store_root=store_root, data_ref=data_ref)


def _extra_metadata_for(
    spec: VisualizationSpec, *, version_id: str, version_number: int
) -> dict[str, Any]:
    return {
        "visualization_id": spec.visualization_id,
        "visualization_version_id": version_id,
        "visualization_version_number": version_number,
        "analysis_result_id": spec.analysis_result_id,
        "source_result_id": spec.analysis_result_id,
    }


def _load_chart_data(
    validated: ValidatedResultArtifact, spec: VisualizationSpec
) -> tuple[ChartRegistration, VisualizationData]:
    registration = get_chart_registration(spec.chart_type)
    issues = registration.adapter.validate(validated, spec)
    if issues:
        raise VisualizationDataIntegrityError(
            "source data is invalid for visualization: "
            + "; ".join(str(issue) for issue in issues)
        )
    data = registration.adapter.load(validated, spec)
    return registration, data


def _source_bytes_changed(
    *,
    analysis_result_id: str,
    data_ref: VisualizationDataRef,
    store_root: str | Path,
) -> bool:
    """Return True when the artifact bytes no longer match ``data_ref``."""
    try:
        expected = normalize_sha256(data_ref.content_hash)
    except VisualizationDataIntegrityError:
        return False
    if expected is None:
        return False
    try:
        store = ArtifactStore(store_root)
        result = store.load_result(analysis_result_id)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    artifact = next(
        (art for art in result.artifacts if art.artifact_id == data_ref.artifact_id),
        None,
    )
    if artifact is None:
        return False
    path = Path(artifact.file_path)
    try:
        if not path.is_file():
            return False
        actual = _file_sha256(path)
    except (OSError, VisualizationDataIntegrityError):
        return False
    return actual != expected


def _load_source_artifact_for_visualization(
    db: Session,
    *,
    project_id: str,
    visualization: Visualization,
    data_ref: VisualizationDataRef,
    store_root: str | Path,
    allowed_roots: Sequence[str | Path] | None,
) -> ValidatedResultArtifact:
    """Validate the current source artifact, reporting changed bytes as stale."""
    try:
        return load_and_validate_result_artifact(
            db,
            project_id=project_id,
            analysis_result_id=visualization.analysis_result_id,
            data_ref=data_ref,
            store_root=store_root,
            allowed_roots=allowed_roots,
        )
    except VisualizationDataIntegrityError as exc:
        if isinstance(exc, VisualizationStaleError):
            raise
        if _source_bytes_changed(
            analysis_result_id=visualization.analysis_result_id,
            data_ref=data_ref,
            store_root=store_root,
        ):
            raise VisualizationStaleError(
                f"source artifact {data_ref.artifact_id!r} for visualization "
                f"{visualization.id!r} changed since its recorded content_hash"
            ) from exc
        raise


def create_visualization_from_result(
    db: Session,
    *,
    project_id: str,
    store_root: str | Path,
    output_root: str | Path,
    chart_type: str,
    data_ref: VisualizationDataRef | dict[str, Any],
    analysis_result_id: str | None = None,
    spec: VisualizationSpec | dict[str, Any] | None = None,
    user_request: str | None = None,
    lock_root: str | Path | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
) -> tuple[Visualization, VisualizationVersion]:
    """Create baseline visualization v1 from a validated AnalysisResult artifact.

    Rendering and SVG/metadata validation happen in staging before any database
    rows or canonical artifacts are persisted.  Failures leave no visualization
    or version rows and always clean staging.
    """
    from bioa.visualization import publication

    resolved_result_id = _resolve_result_id(
        analysis_result_id=analysis_result_id,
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
    registration, data = _load_chart_data(validated, prepared_spec)
    version_id = new_version_id()
    staged = publication.render_to_staging(
        output_root=output_root,
        spec=prepared_spec,
        data=data,
        registration=registration,
        version_id=version_id,
        version_number=1,
        parent_version_id=None,
        extra_metadata=_extra_metadata_for(
            prepared_spec, version_id=version_id, version_number=1
        ),
    )
    try:
        visualization, version = publication.publish_staged_version(
            db,
            staged=staged,
            project_id=project_id,
            operation="CREATE",
            user_request=user_request,
            lock_root=lock_root,
        )
    finally:
        staged.cleanup_staging()
    return visualization, version


def apply_visualization_intent(
    db: Session,
    *,
    project_id: str,
    visualization_id: str,
    intent: VisualizationIntent,
    store_root: str | Path,
    output_root: str | Path,
    user_request: str | None = None,
    lock_root: str | Path | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
    expected_parent_version_id: str | None = None,
    expected_version_number: int | None = None,
) -> VisualizationVersion:
    """Apply an executable intent patch to the current version as a new version.

    Only executable in-place operations are accepted (clarification, control,
    analysis and chart-change intents raise ``VisualizationPatchError``).  The
    source artifact is re-validated read-only; rendering occurs in staging and
    publication is guarded by optimistic parent/version expectations.
    """
    from bioa.visualization import publication

    visualization = versioning.get_visualization(db, visualization_id)
    if visualization.project_id != project_id:
        raise VisualizationOwnershipError(
            f"visualization {visualization_id!r} belongs to project "
            f"{visualization.project_id!r}, not {project_id!r}"
        )
    current = versioning.get_current_version(db, visualization_id)
    try:
        current_spec = versioning.version_spec(current)
    except VisualizationSpecError as exc:
        raise VisualizationDataIntegrityError(
            f"version {current.id!r} has an invalid stored spec: {exc}"
        ) from exc
    if current_spec.visualization_id != visualization.id:
        raise VisualizationDataIntegrityError(
            f"version spec visualization_id {current_spec.visualization_id!r} "
            f"does not match visualization {visualization.id!r}"
        )
    if current_spec.analysis_result_id != visualization.analysis_result_id:
        raise VisualizationValidationError(
            f"version spec analysis_result_id {current_spec.analysis_result_id!r} "
            f"does not match visualization analysis_result_id "
            f"{visualization.analysis_result_id!r}"
        )
    if current_spec.chart_type != visualization.chart_type:
        raise VisualizationChartTypeMismatchError(
            f"version spec chart_type {current_spec.chart_type!r} does not match "
            f"visualization chart_type {visualization.chart_type!r}"
        )

    validated_intent = validate_intent(
        intent, chart_type=current_spec.chart_type
    )
    if (
        validated_intent.target_visualization_id is not None
        and validated_intent.target_visualization_id != visualization_id
    ):
        raise VisualizationPatchError(
            f"intent targets visualization {validated_intent.target_visualization_id!r}, "
            f"not {visualization_id!r}"
        )
    new_spec = apply_intent(current_spec, validated_intent)
    if new_spec.visualization_id != visualization.id:
        raise VisualizationValidationError(
            f"patched spec visualization_id {new_spec.visualization_id!r} does not "
            f"match visualization {visualization.id!r}"
        )
    if new_spec.analysis_result_id != visualization.analysis_result_id:
        raise VisualizationValidationError(
            f"patched spec analysis_result_id {new_spec.analysis_result_id!r} "
            f"does not match visualization analysis_result_id "
            f"{visualization.analysis_result_id!r}"
        )
    if new_spec.chart_type != visualization.chart_type:
        raise VisualizationChartTypeMismatchError(
            f"patched spec chart_type {new_spec.chart_type!r} does not match "
            f"visualization chart_type {visualization.chart_type!r}"
        )
    assert validated_intent.operation is not None
    operation = validated_intent.operation.value

    registration = get_chart_registration(new_spec.chart_type)
    if registration.chart_type != visualization.chart_type:
        raise VisualizationChartTypeMismatchError(
            f"registered chart_type {registration.chart_type!r} does not match "
            f"visualization chart_type {visualization.chart_type!r}"
        )
    validated = _load_source_artifact_for_visualization(
        db,
        project_id=project_id,
        visualization=visualization,
        data_ref=new_spec.data_ref,
        store_root=store_root,
        allowed_roots=allowed_roots,
    )
    issues = registration.adapter.validate(validated, new_spec)
    if issues:
        raise VisualizationDataIntegrityError(
            "source data is invalid for visualization: "
            + "; ".join(str(issue) for issue in issues)
        )
    data = registration.adapter.load(validated, new_spec)

    versions = versioning.list_versions(db, visualization_id)
    expected_next = max((v.version_number for v in versions), default=0) + 1
    parent_version_id = current.id
    publish_expected_parent = (
        expected_parent_version_id
        if expected_parent_version_id is not None
        else current.id
    )
    publish_expected_number = (
        expected_version_number
        if expected_version_number is not None
        else expected_next
    )
    version_id = new_version_id()
    staged = publication.render_to_staging(
        output_root=output_root,
        spec=new_spec,
        data=data,
        registration=registration,
        version_id=version_id,
        version_number=expected_next,
        parent_version_id=parent_version_id,
        extra_metadata=_extra_metadata_for(
            new_spec, version_id=version_id, version_number=expected_next
        ),
    )
    try:
        _visualization, version = publication.publish_staged_version(
            db,
            staged=staged,
            project_id=None,
            operation=operation,
            user_request=user_request or validated_intent.raw_user_request,
            expected_parent_version_id=publish_expected_parent,
            expected_version_number=publish_expected_number,
            lock_root=lock_root,
        )
    finally:
        staged.cleanup_staging()
    return version


def _canonical_artifact_ok(
    version: VisualizationVersion, *, output_root: str | Path
) -> bool:
    """Return True when the version's recorded SVG ref exists with matching hash."""
    refs = version.output_artifact_refs_json or []
    if not isinstance(refs, list):
        return False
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
        return False
    path = Path(selected["path"])
    if not path.is_absolute():
        path = Path(output_root) / path
    raw_sha = selected.get("sha256")
    if raw_sha is None:
        raw_sha = selected.get("content_hash")
    try:
        recorded = normalize_sha256(raw_sha)
    except VisualizationDataIntegrityError:
        return False
    if recorded is None:
        return False
    try:
        if not path.is_file():
            return False
        actual = _file_sha256(path)
    except (OSError, VisualizationDataIntegrityError):
        return False
    return actual == recorded


def restore_visualization_version(
    db: Session,
    *,
    visualization_id: str,
    version_id_or_number: str | int,
    store_root: str | Path,
    output_root: str | Path,
    lock_root: str | Path | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
) -> VisualizationVersion:
    """Point the visualization at an existing version without new history.

    The target version must belong to the visualization.  If its recorded
    canonical render artifact is missing or corrupted it is deterministically
    regenerated and hash-verified before the current pointer is switched.
    """
    from bioa.visualization import publication

    versioning.get_visualization(db, visualization_id)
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
    elif isinstance(version_id_or_number, str):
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
    else:
        raise VisualizationValidationError(
            "version_id_or_number must be a version id or version number"
        )

    if not _canonical_artifact_ok(target, output_root=output_root):
        publication.regenerate_version_artifact(
            db,
            version_id=target.id,
            store_root=store_root,
            output_root=output_root,
            allowed_roots=allowed_roots,
        )
    return versioning.restore_version(
        db,
        visualization_id=visualization_id,
        version_id_or_number=target.id,
        lock_root=lock_root,
    )
