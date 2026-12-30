"""Visualization ownership/integrity validation and initial publication (WP2-A).

The service layer validates that a visualization request references data owned
by the requested project, that the backing artifact bytes match their recorded
SHA-256 digests, and that rendering/publication succeeds before any immutable
visualization rows are persisted.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from bioa.db.models import (
    Project,
    ProjectContext,
    Visualization,
    VisualizationVersion,
)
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
    metadata: dict[str, Any] = field(default_factory=dict)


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


_GROUP_PROVENANCE_KEYS = ("group", "metadata", "sample_metadata")
_CONFIRMED_DATASET_STATUSES = ("user_provided", "user_confirmed")
_DATASET_DESIGN_FIELDS = ("experimental_design", "sample_metadata")
_GROUP_SAMPLE_ALIASES = ("sample", "sample_id", "样本")
_GROUP_COLUMN_ALIASES = ("group", "group_name", "condition", "分组")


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


def _read_local_table(path: Path) -> tuple[list[str], list[list[str]]]:
    """Read a delimited group/matrix table locally with the stdlib only."""
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"file not found: {p}")
    suffix = p.suffix.lower()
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


def _normalize_column_token(value: Any) -> str:
    return (
        str(value or "")
        .strip()
        .lower()
        .replace(" ", "")
        .replace("_", "")
        .replace("-", "")
    )


def _resolve_group_column(
    header: Sequence[str],
    requested: str | None,
    aliases: Sequence[str],
) -> str | None:
    if requested is not None and str(requested).strip():
        requested_text = str(requested).strip()
        for name in header:
            if str(name).strip() == requested_text:
                return str(name)
        normalized = _normalize_column_token(requested_text)
        if normalized:
            for name in header:
                if _normalize_column_token(name) == normalized:
                    return str(name)
        return None
    lookup: dict[str, str] = {}
    for name in header:
        token = _normalize_column_token(name)
        if token:
            lookup.setdefault(token, str(name))
    for alias in aliases:
        token = _normalize_column_token(alias)
        if token in lookup:
            return lookup[token]
    return None


def _base_group_metadata(*, dataset_id: str | None) -> dict[str, Any]:
    return {
        "status": "absent",
        "source_path": None,
        "source_sha256": None,
        "sample_column": None,
        "group_column": None,
        "dataset_id": dataset_id,
        "field_status": None,
        "assignments": {},
        "reason": None,
    }


def _resolve_allowed_path(
    raw_path: str, roots: Sequence[Path]
) -> tuple[Path | None, str | None]:
    """Resolve a path and require it to stay within the allowed project roots."""
    path = Path(raw_path)
    if path.is_absolute():
        try:
            resolved = path.resolve()
        except OSError as exc:
            return None, f"unable to resolve path {raw_path}: {exc}"
        if not any(resolved.is_relative_to(root) for root in roots):
            return None, f"path {raw_path} is outside allowed project roots"
        return resolved, None
    inside: list[Path] = []
    for root in roots:
        try:
            resolved = (root / path).resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(root):
            continue
        if resolved.is_file():
            return resolved, None
        inside.append(resolved)
    if inside:
        return inside[0], None
    return None, f"path {raw_path} is outside allowed project roots"


def _load_dataset_spec_for_skill(
    db: Session,
    *,
    project_id: str,
    skill_name: str,
    roots: Sequence[Path],
) -> tuple[dict[str, Any] | None, str | None]:
    field_key = f"dataset_spec:{skill_name}"
    row = db.execute(
        select(ProjectContext).where(
            ProjectContext.project_id == project_id,
            ProjectContext.field_key == field_key,
        )
    ).scalar_one_or_none()
    if row is None or not isinstance(row.value_json, Mapping):
        return None, f"no DatasetSpec context recorded for {field_key}"
    value = row.value_json.get("value")
    if not isinstance(value, Mapping):
        return None, f"DatasetSpec context {field_key} has no value object"
    raw_path = value.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, f"DatasetSpec context {field_key} has no path"
    resolved, path_error = _resolve_allowed_path(raw_path, roots)
    if resolved is None:
        return None, f"DatasetSpec {path_error}"
    if not resolved.is_file():
        return None, f"DatasetSpec file not found: {raw_path}"
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        return None, f"unable to read DatasetSpec JSON {raw_path}: {exc}"
    if not isinstance(payload, Mapping):
        return None, f"DatasetSpec JSON {raw_path} is not an object"
    schema = payload.get("schema_version")
    if isinstance(schema, str) and schema and schema != "bioa.dataset_spec/v1":
        return None, f"unsupported DatasetSpec schema_version {schema!r}"
    return dict(payload), None


def _confirmed_dataset_field(
    payload: Mapping[str, Any],
) -> tuple[str | None, str | None, Mapping[str, Any] | None]:
    fields = payload.get("fields")
    observed_status: str | None = None
    for field_name in _DATASET_DESIGN_FIELDS:
        record = fields.get(field_name) if isinstance(fields, Mapping) else None
        status: str | None = None
        value_obj: Any = None
        if isinstance(record, Mapping):
            raw_status = record.get("status")
            if isinstance(raw_status, str) and raw_status.strip():
                status = raw_status.strip()
                if observed_status is None:
                    observed_status = status
            value_obj = record.get("value")
        if status in _CONFIRMED_DATASET_STATUSES:
            if not isinstance(value_obj, Mapping):
                top_level = payload.get(field_name)
                value_obj = top_level if isinstance(top_level, Mapping) else {}
            return field_name, status, value_obj
    return None, observed_status, None


def _design_setting(
    payload: Mapping[str, Any],
    field_name: str,
    value_obj: Mapping[str, Any] | None,
    key: str,
) -> Any:
    if isinstance(value_obj, Mapping):
        value = value_obj.get(key)
        if value is not None and str(value).strip():
            return value
    top_level = payload.get(field_name)
    if isinstance(top_level, Mapping):
        value = top_level.get(key)
        if value is not None and str(value).strip():
            return value
    return None


def _source_file_matches(
    raw_source_file: str,
    *,
    group_resolved: Path,
    group_sha: str,
    roots: Sequence[Path],
) -> bool:
    source_resolved, _reason = _resolve_allowed_path(raw_source_file, roots)
    if source_resolved is None:
        return False
    if source_resolved == group_resolved:
        return True
    if not source_resolved.is_file():
        return False
    try:
        return _file_sha256(source_resolved) == group_sha
    except VisualizationDataIntegrityError:
        return False


def _resolve_group_provenance(
    db: Session,
    *,
    project_id: str,
    result: AnalysisResult,
    matrix_path: Path,
    roots: Sequence[Path],
) -> dict[str, Any]:
    result_dataset_id = (
        result.dataset_id
        if isinstance(result.dataset_id, str) and result.dataset_id.strip()
        else None
    )
    provenance = result.provenance if isinstance(result.provenance, Mapping) else {}
    input_paths = provenance.get("input_paths")
    if not isinstance(input_paths, Mapping):
        return {
            **_base_group_metadata(dataset_id=result_dataset_id),
            "status": "absent",
            "reason": "result provenance has no input_paths for group metadata",
        }
    group_key = next(
        (key for key in _GROUP_PROVENANCE_KEYS if key in input_paths), None
    )
    if group_key is None:
        return {
            **_base_group_metadata(dataset_id=result_dataset_id),
            "status": "absent",
            "reason": "no group metadata recorded in result provenance",
        }
    raw_path = input_paths.get(group_key)
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {
            **_base_group_metadata(dataset_id=result_dataset_id),
            "status": "invalid",
            "reason": f"group provenance entry {group_key!r} has no path",
        }
    try:
        resolved = Path(raw_path).resolve()
    except OSError as exc:
        return {
            **_base_group_metadata(dataset_id=result_dataset_id),
            "status": "invalid",
            "reason": f"unable to resolve group metadata path {raw_path}: {exc}",
        }
    if not any(resolved.is_relative_to(root) for root in roots):
        return {
            **_base_group_metadata(dataset_id=result_dataset_id),
            "status": "invalid",
            "reason": f"group metadata path {raw_path} is outside allowed project roots",
        }
    if not resolved.is_file():
        return {
            **_base_group_metadata(dataset_id=result_dataset_id),
            "status": "invalid",
            "reason": f"group metadata file is missing: {raw_path}",
        }
    try:
        group_sha = _file_sha256(resolved)
    except VisualizationDataIntegrityError as exc:
        return {
            **_base_group_metadata(dataset_id=result_dataset_id),
            "status": "invalid",
            "reason": f"unable to read group metadata file: {exc}",
        }
    meta = _base_group_metadata(dataset_id=result_dataset_id)
    meta["source_path"] = str(resolved)
    meta["source_sha256"] = group_sha
    input_hashes = provenance.get("input_hashes")
    if (
        isinstance(input_hashes, Mapping)
        and group_key in input_hashes
        and input_hashes.get(group_key) not in (None, "")
    ):
        try:
            recorded = normalize_sha256(input_hashes.get(group_key))
        except VisualizationDataIntegrityError as exc:
            return {
                **meta,
                "status": "invalid",
                "reason": f"recorded group metadata hash is invalid: {exc}",
            }
        if recorded is not None and recorded != group_sha:
            return {
                **meta,
                "status": "invalid",
                "reason": (
                    f"group metadata file sha256 {group_sha} does not match "
                    f"recorded input hash {recorded}"
                ),
            }

    spec_payload, spec_error = _load_dataset_spec_for_skill(
        db,
        project_id=project_id,
        skill_name=result.skill_name,
        roots=roots,
    )
    if spec_payload is None:
        return {
            **meta,
            "status": "unconfirmed",
            "reason": spec_error,
        }
    dataset_id_value = spec_payload.get("dataset_id")
    if isinstance(dataset_id_value, str) and dataset_id_value.strip():
        meta["dataset_id"] = dataset_id_value
    field_name, field_status, value_obj = _confirmed_dataset_field(spec_payload)
    if field_name is None:
        if field_status:
            reason = (
                f"DatasetSpec field status {field_status!r} is not "
                "user_provided/user_confirmed"
            )
        else:
            reason = (
                "DatasetSpec has no confirmed experimental_design or "
                "sample_metadata field"
            )
        return {
            **meta,
            "status": "unconfirmed",
            "field_status": field_status,
            "reason": reason,
        }
    meta["field_status"] = field_status
    source_file = _design_setting(
        spec_payload, field_name, value_obj, "source_file"
    )
    if source_file is not None and not _source_file_matches(
        str(source_file),
        group_resolved=resolved,
        group_sha=group_sha,
        roots=roots,
    ):
        return {
            **meta,
            "status": "unconfirmed",
            "reason": "DatasetSpec source_file does not match group metadata file",
        }

    try:
        group_header, group_rows = _read_local_table(resolved)
    except (OSError, ValueError, UnicodeError, csv.Error) as exc:
        return {
            **meta,
            "status": "invalid",
            "reason": f"unable to read group metadata table: {exc}",
        }
    if not group_header:
        return {
            **meta,
            "status": "invalid",
            "reason": "group metadata table is empty",
        }
    requested_sample_col = _design_setting(
        spec_payload, field_name, value_obj, "sample_column"
    )
    requested_group_col = _design_setting(
        spec_payload, field_name, value_obj, "group_column"
    )
    sample_col = _resolve_group_column(
        group_header, requested_sample_col, _GROUP_SAMPLE_ALIASES
    )
    if sample_col is None:
        reason = (
            f"sample column {requested_sample_col!r} not found in group "
            "metadata table"
            if requested_sample_col is not None
            else "missing sample column in group metadata table"
        )
        return {**meta, "status": "invalid", "reason": reason}
    group_col = _resolve_group_column(
        group_header, requested_group_col, _GROUP_COLUMN_ALIASES
    )
    if group_col is None:
        reason = (
            f"group column {requested_group_col!r} not found in group "
            "metadata table"
            if requested_group_col is not None
            else "missing group column in group metadata table"
        )
        return {
            **meta,
            "status": "invalid",
            "sample_column": sample_col,
            "reason": reason,
        }
    meta["sample_column"] = sample_col
    meta["group_column"] = group_col
    sample_index = group_header.index(sample_col)
    group_index = group_header.index(group_col)
    width = len(group_header)
    assignments: dict[str, str] = {}
    for raw_row in group_rows:
        cells = [str(cell) for cell in raw_row]
        if len(cells) < width:
            cells = cells + [""] * (width - len(cells))
        sample = cells[sample_index].strip()
        group = cells[group_index].strip()
        if not sample or not group:
            continue
        assignments[sample] = group
    if not assignments:
        return {
            **meta,
            "status": "invalid",
            "reason": "group metadata table has no sample/group assignments",
        }
    try:
        matrix_header, _matrix_rows = _read_local_table(Path(matrix_path))
    except (OSError, ValueError, UnicodeError, csv.Error) as exc:
        return {
            **meta,
            "status": "invalid",
            "reason": f"unable to read matrix header for group coverage check: {exc}",
        }
    if len(matrix_header) < 2:
        return {
            **meta,
            "status": "invalid",
            "reason": "matrix has no sample columns for group coverage check",
        }
    matrix_samples = [str(sample) for sample in matrix_header[1:]]
    missing = [sample for sample in matrix_samples if sample not in assignments]
    if missing:
        return {
            **meta,
            "status": "invalid",
            "reason": (
                "group metadata does not cover all matrix samples: "
                + ", ".join(missing)
            ),
        }
    return {
        **meta,
        "status": "confirmed",
        "assignments": assignments,
        "reason": None,
    }


def _load_project_and_result(
    db: Session,
    *,
    project_id: str,
    analysis_result_id: str,
    store_root: str | Path,
) -> tuple[Project, AnalysisResult]:
    project = db.get(Project, project_id)
    if project is None:
        raise VisualizationOwnershipError(f"project not found: {project_id}")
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
    return project, result


def load_and_validate_pca_source(
    db: Session,
    *,
    project_id: str,
    analysis_result_id: str,
    data_ref: VisualizationDataRef | dict[str, Any],
    store_root: str | Path,
    allowed_roots: Sequence[str | Path] | None = None,
) -> ValidatedResultArtifact:
    """Load a PCA matrix source (artifact or ``input:<key>``) with group gate."""
    ref = _coerce_data_ref(data_ref)
    if ref.artifact_id.startswith("input:"):
        key = ref.artifact_id[len("input:") :]
        if not key.strip():
            raise VisualizationOwnershipError(
                f"invalid input reference {ref.artifact_id!r}"
            )
        project, result = _load_project_and_result(
            db,
            project_id=project_id,
            analysis_result_id=analysis_result_id,
            store_root=store_root,
        )
        roots = _allowed_artifact_roots(
            store_root=store_root,
            project=project,
            allowed_roots=allowed_roots,
        )
        provenance = result.provenance if isinstance(result.provenance, Mapping) else None
        if not isinstance(provenance, Mapping):
            raise VisualizationOwnershipError(
                f"analysis result {analysis_result_id!r} has no provenance for "
                f"input reference {ref.artifact_id!r}"
            )
        input_paths = provenance.get("input_paths")
        if not isinstance(input_paths, Mapping) or key not in input_paths:
            raise VisualizationOwnershipError(
                f"input reference {ref.artifact_id!r} not found in analysis "
                f"result {analysis_result_id!r} provenance input_paths"
            )
        raw_path = input_paths.get(key)
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise VisualizationOwnershipError(
                f"input reference {ref.artifact_id!r} has no recorded path"
            )
        try:
            resolved = Path(raw_path).resolve()
        except OSError as exc:
            raise VisualizationDataIntegrityError(
                f"unable to resolve input reference path {raw_path}: {exc}"
            ) from exc
        if not any(resolved.is_relative_to(root) for root in roots):
            raise VisualizationOwnershipError(
                f"input reference {ref.artifact_id!r} file path {raw_path} is "
                "outside the allowed project roots"
            )
        if not resolved.is_file():
            raise VisualizationDataIntegrityError(
                f"input reference {ref.artifact_id!r} file is missing or not a "
                f"regular file: {raw_path}"
            )
        actual = _file_sha256(resolved)
        input_hashes = provenance.get("input_hashes")
        if (
            not isinstance(input_hashes, Mapping)
            or key not in input_hashes
            or input_hashes.get(key) in (None, "")
        ):
            raise VisualizationDataIntegrityError(
                f"input reference {ref.artifact_id!r} has no recorded input hash"
            )
        recorded_input = normalize_sha256(input_hashes.get(key))
        if recorded_input is None:
            raise VisualizationDataIntegrityError(
                f"input reference {ref.artifact_id!r} has no recorded input hash"
            )
        if recorded_input != actual:
            raise VisualizationStaleError(
                f"input reference {ref.artifact_id!r} recorded input hash "
                f"{recorded_input} does not match actual sha256 {actual}"
            )
        ref_hash = normalize_sha256(ref.content_hash)
        if ref_hash is not None and ref_hash != actual:
            raise VisualizationStaleError(
                f"data_ref.content_hash {ref_hash} does not match input "
                f"{ref.artifact_id!r} actual sha256 {actual}"
            )
        artifact = ArtifactRecord(
            artifact_id=ref.artifact_id,
            name=key,
            file_path=str(resolved),
            checksum=actual,
        )
        validated = ValidatedResultArtifact(
            result=result,
            artifact=artifact,
            artifact_path=resolved,
            sha256=actual,
        )
        matrix_path = resolved
        matrix_origin = ref.artifact_id
    else:
        validated = load_and_validate_result_artifact(
            db,
            project_id=project_id,
            analysis_result_id=analysis_result_id,
            data_ref=ref,
            store_root=store_root,
            allowed_roots=allowed_roots,
        )
        project = db.get(Project, project_id)
        if project is None:
            raise VisualizationOwnershipError(f"project not found: {project_id}")
        roots = _allowed_artifact_roots(
            store_root=store_root,
            project=project,
            allowed_roots=allowed_roots,
        )
        matrix_path = validated.artifact_path
        matrix_origin = "artifact"
    group = _resolve_group_provenance(
        db,
        project_id=project.id,
        result=validated.result,
        matrix_path=matrix_path,
        roots=roots,
    )
    return ValidatedResultArtifact(
        result=validated.result,
        artifact=validated.artifact,
        artifact_path=validated.artifact_path,
        sha256=validated.sha256,
        metadata={
            "pca": {
                "matrix_origin": matrix_origin,
                "group": group,
            }
        },
    )


def load_and_validate_visualization_source(
    db: Session,
    *,
    project_id: str,
    chart_type: str,
    analysis_result_id: str,
    data_ref: VisualizationDataRef | dict[str, Any],
    store_root: str | Path,
    allowed_roots: Sequence[str | Path] | None = None,
) -> ValidatedResultArtifact:
    """Load chart source data; PCA resolves matrix/group provenance."""
    if str(chart_type or "").strip() == "pca":
        return load_and_validate_pca_source(
            db,
            project_id=project_id,
            analysis_result_id=analysis_result_id,
            data_ref=data_ref,
            store_root=store_root,
            allowed_roots=allowed_roots,
        )
    return load_and_validate_result_artifact(
        db,
        project_id=project_id,
        analysis_result_id=analysis_result_id,
        data_ref=data_ref,
        store_root=store_root,
        allowed_roots=allowed_roots,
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

    validated = load_and_validate_visualization_source(
        db,
        project_id=project_id,
        chart_type=chart_type,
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
        return load_and_validate_visualization_source(
            db,
            project_id=project_id,
            chart_type=visualization.chart_type,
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
    validated = load_and_validate_visualization_source(
        db,
        project_id=project_id,
        chart_type=chart_type,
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
