"""Unified DatasetSpec model (Roadmap Phase 1.1).

The DatasetSpec is the canonical description of one user dataset.  Every
field carries an explicit *epistemic status* so downstream skills and the
orchestrator can tell apart:

* ``user_provided``     — the user explicitly supplied the value;
* ``system_inferred``   — the profiler/LLM inferred it (not a fact yet);
* ``user_confirmed``    — the user confirmed an inferred value;
* ``undetermined``      — unknown and requires clarification before execution.

Critical experimental-design information (group assignment, expression scale)
must never be silently inferred: ``requires_confirmation()`` lists the fields
that are inferred but not yet confirmed.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator


class FieldStatus(str, Enum):
    USER_PROVIDED = "user_provided"
    SYSTEM_INFERRED = "system_inferred"
    USER_CONFIRMED = "user_confirmed"
    UNDETERMINED = "undetermined"


CRITICAL_FIELDS = ("experimental_design", "expression_scale")


class DatasetFile(BaseModel):
    path: str
    role: str | None = None
    format: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    read_only: bool = True

    @classmethod
    def from_path(cls, path: str | Path, *, role: str | None = None) -> "DatasetFile":
        p = Path(path)
        sha = None
        size = None
        if p.is_file():
            size = p.stat().st_size
            h = hashlib.sha256()
            with p.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            sha = h.hexdigest()
        return cls(
            path=str(p.resolve()), role=role, format=p.suffix.lower().lstrip(".") or None,
            size_bytes=size, sha256=sha,
        )


class FieldRecord(BaseModel):
    """One tracked field with provenance and confidence."""

    value: Any = None
    status: FieldStatus = FieldStatus.UNDETERMINED
    source: str = "system"
    evidence: str | None = None
    confidence: float = 0.0
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class DatasetSpec(BaseModel):
    dataset_id: str = Field(default_factory=lambda: f"ds-{uuid.uuid4().hex[:12]}")
    assay_type: str = "unknown"  # bulk_rnaseq, single_cell, proteomics, clinical, ...
    data_type: str = "unknown"  # counts_matrix, expression_matrix, sample_metadata, ...
    files: list[DatasetFile] = Field(default_factory=list)

    feature_id: dict[str, Any] = Field(default_factory=dict)
    sample_metadata: dict[str, Any] = Field(default_factory=dict)
    expression_scale: str | None = None
    experimental_design: dict[str, Any] = Field(default_factory=dict)

    quality_report: dict[str, Any] = Field(default_factory=dict)
    field_confidence: dict[str, float] = Field(default_factory=dict)
    source_information: dict[str, Any] = Field(default_factory=dict)

    # Explicit field status registry: field -> FieldRecord
    fields: dict[str, FieldRecord] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    schema_version: str = "bioa.dataset_spec/v1"

    # --- value access -----------------------------------------------------
    _FIELD_ATTRS = (
        "assay_type", "data_type", "feature_id", "sample_metadata",
        "expression_scale", "experimental_design",
    )

    def set_user_provided(self, field: str, value: Any, *, evidence: str | None = None) -> None:
        self._set(field, value, FieldStatus.USER_PROVIDED, source="user", evidence=evidence, confidence=1.0)

    def set_inferred(self, field: str, value: Any, *, source: str = "profiler",
                     evidence: str | None = None, confidence: float = 0.5) -> None:
        self._set(field, value, FieldStatus.SYSTEM_INFERRED, source=source,
                  evidence=evidence, confidence=confidence)

    def confirm(
        self,
        field: str,
        value: Any | None = None,
        *,
        evidence: str | None = None,
        source: str = "user",
    ) -> None:
        current = self.fields.get(field)
        if value is None and current is not None:
            value = current.value
        self._set(field, value, FieldStatus.USER_CONFIRMED, source=source,
                  evidence=evidence or "confirmed by user", confidence=1.0)

    def mark_undetermined(self, field: str, *, evidence: str | None = None) -> None:
        self._set(field, None, FieldStatus.UNDETERMINED, source="system",
                  evidence=evidence, confidence=0.0)

    def _set(self, field: str, value: Any, status: FieldStatus, *, source: str,
             evidence: str | None, confidence: float) -> None:
        if field not in self._FIELD_ATTRS:
            raise KeyError(f"unknown DatasetSpec field: {field!r}")
        if not isinstance(status, FieldStatus):
            status = FieldStatus(status)
        setattr(self, field, value)
        self.fields[field] = FieldRecord(
            value=value, status=status, source=source, evidence=evidence, confidence=confidence,
        )
        self.field_confidence[field] = confidence

    def field_status(self, field: str) -> FieldStatus:
        if field in self.fields:
            return self.fields[field].status
        value = getattr(self, field, None)
        if value in (None, {}, [], "unknown"):
            return FieldStatus.UNDETERMINED
        return FieldStatus.SYSTEM_INFERRED

    def is_confirmed(self, field: str) -> bool:
        return self.field_status(field) in (FieldStatus.USER_PROVIDED, FieldStatus.USER_CONFIRMED)

    def requires_confirmation(self) -> list[str]:
        """Critical fields that were inferred (or undetermined) and not confirmed."""
        pending: list[str] = []
        for field in CRITICAL_FIELDS:
            status = self.field_status(field)
            value = getattr(self, field, None)
            if status == FieldStatus.UNDETERMINED or (
                status == FieldStatus.SYSTEM_INFERRED and value not in (None, {}, [])
            ):
                pending.append(field)
        return pending

    def summary(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "assay_type": self.assay_type,
            "data_type": self.data_type,
            "expression_scale": self.expression_scale,
            "files": [f.model_dump() for f in self.files],
            "field_status": {k: v.status.value for k, v in self.fields.items()},
            "requires_confirmation": self.requires_confirmation(),
            "warnings": list(self.warnings),
        }

    def dumps(self) -> str:
        return self.model_dump_json(indent=2)

    @classmethod
    def loads(cls, text: str) -> "DatasetSpec":
        spec = cls.model_validate_json(text)
        spec._normalize_fields()
        return spec

    def _normalize_fields(self) -> None:
        for field in self._FIELD_ATTRS:
            rec = self.fields.get(field)
            if rec is not None:
                setattr(self, field, rec.value)

    @field_validator("expression_scale")
    @classmethod
    def _check_scale(cls, value: str | None) -> str | None:
        if value is None:
            return value
        allowed = {"counts", "tpm", "fpkm", "logcpm", "other"}
        if value not in allowed:
            raise ValueError(f"expression_scale must be one of {sorted(allowed)}")
        return value

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.model_dump_json(indent=2) + "\n", encoding="utf-8")
        return target
