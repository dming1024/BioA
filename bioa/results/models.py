"""Unified AnalysisResult & Artifact models (Roadmap Phase 4.1–4.2)."""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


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

    def artifact(self, name: str) -> ArtifactRecord | None:
        for art in self.artifacts:
            if art.name == name:
                return art
        return None

    def to_json(self) -> str:
        return self.model_dump_json(indent=2)

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json() + "\n", encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: str | Path) -> "AnalysisResult":
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))
