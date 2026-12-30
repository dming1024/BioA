"""Unified AnalysisResult & Artifact models (Roadmap Phase 4.1–4.2)."""

from __future__ import annotations

import errno
import hashlib
import os
import tempfile
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ArtifactType(str, Enum):
    TABLE = "TABLE"
    FIGURE = "FIGURE"
    REPORT = "REPORT"
    JSON = "JSON"
    MODEL = "MODEL"
    MATRIX = "MATRIX"
    DIRECTORY = "DIRECTORY"
    OTHER = "OTHER"


class ResultStatus(str, Enum):
    SUCCESS = "SUCCESS"
    PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
    FAILED = "FAILED"
    INVALID_RESULT = "INVALID_RESULT"


class ResultImmutabilityError(RuntimeError):
    """Raised when code attempts to overwrite an existing persisted AnalysisResult."""


SUPPORTED_ANALYSIS_RESULT_SCHEMAS = ("bioa.analysis_result/v1",)


_KIND_MAP = {
    "table": ArtifactType.TABLE,
    "figure": ArtifactType.FIGURE,
    "report": ArtifactType.REPORT,
    "log": ArtifactType.OTHER,
    "other": ArtifactType.OTHER,
}


def infer_artifact_type(kind: str | None, path: str | None = None) -> ArtifactType:
    if kind and kind.lower() in _KIND_MAP:
        return _KIND_MAP[kind.lower()]
    suffix = Path(path or "").suffix.lower()
    if suffix in {".csv", ".tsv", ".txt"}:
        return ArtifactType.TABLE
    if suffix in {".json", ".yaml", ".yml"}:
        return ArtifactType.JSON
    if suffix in {".png", ".pdf", ".svg", ".jpg", ".tif", ".tiff"}:
        return ArtifactType.FIGURE
    if suffix in {".md", ".html", ".docx"}:
        return ArtifactType.REPORT
    if suffix in {".rds", ".h5ad", ".pkl", ".joblib"}:
        return ArtifactType.MODEL
    return ArtifactType.OTHER


def new_result_id() -> str:
    return f"res-{uuid.uuid4().hex[:12]}"


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class ArtifactRecord(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    artifact_id: str = Field(default_factory=lambda: f"art-{uuid.uuid4().hex[:12]}")
    artifact_type: ArtifactType = ArtifactType.OTHER
    name: str
    file_path: str
    schema_: dict[str, Any] = Field(default_factory=dict, alias="schema")
    parent_result_id: str | None = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    checksum: str | None = None
    size_bytes: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_legacy_fields(cls, data: Any) -> Any:
        """Accept legacy artifact payload aliases without rewriting files."""
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        if not normalized.get("file_path"):
            for alias in ("path", "filepath", "file"):
                if normalized.get(alias):
                    normalized["file_path"] = normalized[alias]
                    break
        if not normalized.get("name") and normalized.get("artifact"):
            normalized["name"] = normalized["artifact"]
        if normalized.get("checksum") is None and normalized.get("sha256"):
            normalized["checksum"] = normalized["sha256"]
        if not normalized.get("artifact_type") and normalized.get("kind"):
            normalized["artifact_type"] = infer_artifact_type(
                str(normalized["kind"]), str(normalized.get("file_path") or "")
            )
        return normalized

    @classmethod
    def from_file(
        cls,
        name: str,
        path: str | Path,
        *,
        kind: str | None = None,
        artifact_type: ArtifactType | None = None,
        parent_result_id: str | None = None,
        schema: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        checksum: str | None = None,
    ) -> "ArtifactRecord":
        p = Path(path)
        computed = checksum or _sha256_file(p)
        return cls(
            artifact_type=artifact_type or infer_artifact_type(kind, str(p)),
            name=name,
            file_path=str(p),
            schema_=dict(schema or {}),
            parent_result_id=parent_result_id,
            checksum=computed,
            size_bytes=p.stat().st_size if p.is_file() else None,
            metadata=dict(metadata or {}),
        )


class AnalysisResult(BaseModel):
    result_id: str = Field(default_factory=new_result_id)
    project_id: str = ""
    task_id: str | None = None
    skill_name: str = ""
    skill_version: str = ""
    status: str = "SUCCESS"  # SUCCESS | PARTIAL_SUCCESS | FAILED | INVALID_RESULT
    dataset_id: str | None = None

    parameters: dict[str, Any] = Field(default_factory=dict)
    summary: dict[str, Any] = Field(default_factory=dict)
    outputs: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[ArtifactRecord] = Field(default_factory=list)
    validation: dict[str, Any] = Field(default_factory=dict)
    provenance: dict[str, Any] = Field(default_factory=dict)

    run_id: str | None = None
    upstream_result_ids: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    schema_version: str = "bioa.analysis_result/v1"

    @model_validator(mode="before")
    @classmethod
    def _normalize_legacy_payload(cls, data: Any) -> Any:
        """Normalize historical AnalysisResult payloads for compatible reading.

        Files on disk are never rewritten. Stored files always use
        ``result_id``; the ``analysis_result_id`` alias used by the 2.0 spec is
        accepted on read as well.
        """
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        if not normalized.get("result_id"):
            for alias in ("analysis_result_id", "id"):
                if normalized.get(alias):
                    normalized["result_id"] = normalized[alias]
                    break
        skill = normalized.get("skill")
        if isinstance(skill, dict):
            if not normalized.get("skill_name") and skill.get("name"):
                normalized["skill_name"] = skill["name"]
            if not normalized.get("skill_version") and skill.get("version"):
                normalized["skill_version"] = skill["version"]
        schema = normalized.get("schema_version") or SUPPORTED_ANALYSIS_RESULT_SCHEMAS[0]
        normalized["schema_version"] = schema
        if schema not in SUPPORTED_ANALYSIS_RESULT_SCHEMAS:
            raise ValueError(
                f"unsupported AnalysisResult schema_version {schema!r}; "
                f"supported: {list(SUPPORTED_ANALYSIS_RESULT_SCHEMAS)}"
            )
        return normalized

    @property
    def analysis_result_id(self) -> str:
        """Spec-compatible alias for the persisted legacy ``result_id``."""
        return self.result_id

    def artifact(self, name: str) -> ArtifactRecord | None:
        for art in self.artifacts:
            if art.name == name:
                return art
        return None

    def to_json(self) -> str:
        return self.model_dump_json(indent=2)

    def save(self, path: str | Path) -> Path:
        """Publish this result once using atomic, exclusive file creation.

        A unique temporary file is written in the target directory and then
        published with ``os.link()`` (which atomically fails if the target
        already exists).  On filesystems that do not support hard links, the
        content is written with ``O_CREAT | O_EXCL`` instead.  Existing results
        are never overwritten: concurrent first-time saves of the same result
        file result in exactly one success and
        :class:`ResultImmutabilityError` for the others.
        """
        target = Path(path)
        if target.exists():
            raise ResultImmutabilityError(
                f"AnalysisResult {self.result_id!r} already exists at {target}; "
                "persisted successful results are immutable. Write a new result ID "
                "or an explicit administrative correction record instead."
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = (self.to_json() + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
        )
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.chmod(tmp, 0o644)
            except OSError:
                pass
            try:
                os.link(tmp, target)
            except FileExistsError as exc:
                raise ResultImmutabilityError(
                    f"AnalysisResult {self.result_id!r} already exists at {target}; "
                    "persisted successful results are immutable. Write a new result ID "
                    "or an explicit administrative correction record instead."
                ) from exc
            except OSError as exc:
                unsupported = {
                    errno.EPERM,
                    errno.EXDEV,
                    getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
                    errno.EOPNOTSUPP,
                    getattr(errno, "ENOSYS", errno.EPERM),
                }
                if exc.errno not in unsupported:
                    raise
                # Filesystem without hard-link support: fall back to an
                # atomic exclusive create.  A failure mid-write removes the
                # partial target so a failed save leaves no corrupt result.
                try:
                    out_fd = os.open(
                        target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644
                    )
                except FileExistsError as exists_exc:
                    raise ResultImmutabilityError(
                        f"AnalysisResult {self.result_id!r} already exists at {target}; "
                        "persisted successful results are immutable. Write a new result ID "
                        "or an explicit administrative correction record instead."
                    ) from exists_exc
                try:
                    with os.fdopen(out_fd, "wb") as out:
                        out.write(payload)
                        out.flush()
                        os.fsync(out.fileno())
                except BaseException:
                    try:
                        target.unlink()
                    except OSError:
                        pass
                    raise
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
        return target

    @classmethod
    def load(cls, path: str | Path) -> "AnalysisResult":
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "AnalysisResult":
        """Validate a legacy or current result payload dict."""
        return cls.model_validate(payload)
