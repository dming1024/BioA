"""Formal Skill validation report schema and parser (BioA 2.0 WP1).

A validation report is hash-bound evidence attached to a Skill package at
``skills/<skill_name>/validation/validation_report.yaml``.  The schema is
versioned as ``bioa.skill_validation/v1``.

Reports are evidence, not marketing: schema validation rejects claims that
skip lower validation levels, marks an automated report as L4, or validate a
report that contains failing tests.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from bioa.validation.validation_levels import (
    LEVEL_ORDER,
    ValidationLevel,
    level_rank,
    levels_up_to,
)

VALIDATION_REPORT_SCHEMA_VERSION = "bioa.skill_validation/v1"
VALIDATION_REPORT_FILENAME = "validation_report.yaml"

REPORT_STATUS_VALIDATED = "validated"
REPORT_STATUS_FAILED = "failed"
REPORT_STATUSES = (REPORT_STATUS_VALIDATED, REPORT_STATUS_FAILED)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_PREFIXED_HEX64_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
EXPERT_REVIEWER_TYPES = {
    "domain_expert",
    "expert",
    "external_expert",
    "human_expert",
    "scientific_reviewer",
}


class ValidationReportError(ValueError):
    """Raised when a validation report is missing, unreadable or invalid."""


class ValidationTestRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    status: Literal["pass", "fail", "skipped"]
    level: ValidationLevel | None = None
    description: str | None = None
    checks: list[dict[str, Any]] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)
    duration_s: float | None = None


class ValidationDatasetRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    description: str | None = None
    path: str | None = None
    sha256: str | None = None
    provenance: str | None = None
    role: str | None = None


class ValidationReviewer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str
    name: str
    reviewed_at: str | None = None
    notes: str | None = None


class SkillValidationReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = VALIDATION_REPORT_SCHEMA_VERSION
    skill_name: str
    skill_version: str
    validation_level: ValidationLevel
    validation_status: str
    validated_at: str
    contract_hash: str
    entrypoint_hash: str
    package_hash: str
    test_suite: list[ValidationTestRecord]
    datasets: list[ValidationDatasetRecord] = Field(default_factory=list)
    expected_results: dict[str, Any] = Field(default_factory=dict)
    observed_results: dict[str, Any] = Field(default_factory=dict)
    tolerances: dict[str, Any] = Field(default_factory=dict)
    environment: dict[str, Any] = Field(default_factory=dict)
    reviewer: ValidationReviewer
    notes: str | list[str] | None = None


def validation_dir(skill_or_contract: Any) -> Path:
    root = getattr(skill_or_contract, "dir", None)
    root_path = Path(root) if root is not None else Path(skill_or_contract)
    if root_path.is_file():
        root_path = root_path.parent
    return root_path / "validation"


def validation_report_path(skill_or_contract: Any) -> Path:
    return validation_dir(skill_or_contract) / VALIDATION_REPORT_FILENAME


def fixtures_dir(skill_or_contract: Any) -> Path:
    return validation_dir(skill_or_contract) / "fixtures"


def expected_dir(skill_or_contract: Any) -> Path:
    return validation_dir(skill_or_contract) / "expected"


def _parse_iso_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("validated_at must be a non-empty ISO-8601 timestamp")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError("validated_at must include a timezone (e.g. trailing Z)")
    return dt


def _hash_errors(report: SkillValidationReport) -> list[str]:
    errors: list[str] = []
    if not (_HEX64_RE.match(report.contract_hash) or _PREFIXED_HEX64_RE.match(report.contract_hash)):
        errors.append(
            "contract_hash must be a SHA-256 hex digest (optionally prefixed with 'sha256:')"
        )
    if not _PREFIXED_HEX64_RE.match(report.entrypoint_hash):
        errors.append("entrypoint_hash must have the form 'sha256:<64-hex>'")
    if not _PREFIXED_HEX64_RE.match(report.package_hash):
        errors.append("package_hash must have the form 'sha256:<64-hex>'")
    return errors


def report_semantic_errors(report: SkillValidationReport) -> list[str]:
    """Validate cross-field/schema rules beyond basic Pydantic types."""
    errors: list[str] = []
    if report.schema_version != VALIDATION_REPORT_SCHEMA_VERSION:
        errors.append(
            f"schema_version must be {VALIDATION_REPORT_SCHEMA_VERSION!r}, "
            f"got {report.schema_version!r}"
        )
    if not report.skill_name.strip():
        errors.append("skill_name must be non-empty")
    if not report.skill_version.strip():
        errors.append("skill_version must be non-empty")
    if report.validation_status not in REPORT_STATUSES:
        errors.append(
            f"validation_status must be one of {list(REPORT_STATUSES)}, "
            f"got {report.validation_status!r}"
        )
    try:
        _parse_iso_timestamp(report.validated_at)
    except ValueError as exc:
        message = str(exc)
        errors.append(
            message if message.startswith("validated_at") else f"validated_at: {message}"
        )
    errors.extend(_hash_errors(report))
    if not report.reviewer.type.strip():
        errors.append("reviewer.type must be non-empty")
    if not report.reviewer.name.strip():
        errors.append("reviewer.name must be non-empty")

    if not report.test_suite:
        errors.append("test_suite must contain at least one test record")
    seen_ids: set[str] = set()
    for record in report.test_suite:
        if not record.id.strip():
            errors.append("test_suite entries require a non-empty id")
        if record.id in seen_ids:
            errors.append(f"duplicate test_suite id: {record.id!r}")
        seen_ids.add(record.id)

    for dataset in report.datasets:
        if not dataset.id.strip():
            errors.append("datasets entries require a non-empty id")
        if dataset.sha256 and not (
            _HEX64_RE.match(dataset.sha256) or _PREFIXED_HEX64_RE.match(dataset.sha256)
        ):
            errors.append(f"dataset {dataset.id!r} sha256 is not a valid SHA-256 digest")

    if report.validation_status == REPORT_STATUS_VALIDATED:
        failing = [t.id for t in report.test_suite if t.status == "fail"]
        if failing:
            errors.append(
                "validated report cannot contain failing tests: " + ", ".join(failing)
            )
        if not report.environment:
            errors.append("validated report must record environment details")
        rank = level_rank(report.validation_level)
        passed_levels = {
            t.level
            for t in report.test_suite
            if t.status == "pass" and t.level is not None
        }
        for required_level in LEVEL_ORDER[: rank + 1]:
            if required_level not in passed_levels:
                errors.append(
                    f"validation_level {report.validation_level.value} requires at least one "
                    f"passing test record at level {required_level.value}"
                )
        if rank >= 2:
            if not report.expected_results:
                errors.append("L2+ report requires documented expected_results")
            if not report.observed_results:
                errors.append("L2+ report requires documented observed_results")
            if not report.tolerances:
                errors.append("L2+ report requires explicit tolerances")
            if not any(
                (d.provenance or "").strip()
                and (d.sha256 or "").strip()
                for d in report.datasets
            ):
                errors.append(
                    "L2+ report requires at least one dataset with sha256 and provenance"
                )
        if rank >= 4:
            reviewer_type = report.reviewer.type.strip().lower()
            if reviewer_type not in EXPERT_REVIEWER_TYPES:
                errors.append(
                    "L4 report requires explicit domain-expert review "
                    f"(reviewer.type one of {sorted(EXPERT_REVIEWER_TYPES)})"
                )
            if not report.reviewer.reviewed_at:
                errors.append("L4 report requires reviewer.reviewed_at")
            if not report.notes:
                errors.append("L4 report requires documented notes/limitations")
    if len(levels_up_to(report.validation_level)) > 1 and report.validation_status == REPORT_STATUS_VALIDATED:
        # Levels must never be skipped: already enforced per-level above.
        pass
    return errors


def parse_validation_report_data(data: Any) -> SkillValidationReport:
    """Parse + schema-validate a report mapping; raises ValidationReportError."""
    if not isinstance(data, dict):
        raise ValidationReportError("validation report must be a mapping")
    try:
        report = SkillValidationReport.model_validate(data)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(p) for p in err.get('loc', ()))}: {err.get('msg')}"
            for err in exc.errors()
        )
        raise ValidationReportError(f"invalid validation report schema: {details}") from exc
    errors = report_semantic_errors(report)
    if errors:
        raise ValidationReportError(
            "invalid validation report: " + "; ".join(errors)
        )
    return report


def load_validation_report(path: str | Path) -> SkillValidationReport:
    path = Path(path)
    if not path.is_file():
        raise ValidationReportError(f"validation report not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValidationReportError(f"cannot read validation report {path}: {exc}") from exc
    return parse_validation_report_data(raw)


def report_to_dict(report: SkillValidationReport) -> dict[str, Any]:
    data = report.model_dump(mode="json", exclude_none=True)
    # Keep stable explicit field ordering for readable YAML files.
    order = [
        "schema_version",
        "skill_name",
        "skill_version",
        "validation_level",
        "validation_status",
        "validated_at",
        "contract_hash",
        "entrypoint_hash",
        "package_hash",
        "test_suite",
        "datasets",
        "expected_results",
        "observed_results",
        "tolerances",
        "environment",
        "reviewer",
        "notes",
    ]
    ordered = {key: data[key] for key in order if key in data}
    for key, value in data.items():
        if key not in ordered:
            ordered[key] = value
    return ordered


def dump_validation_report(report: SkillValidationReport) -> str:
    return yaml.safe_dump(
        report_to_dict(report),
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=120,
    )


def write_validation_report(path: str | Path, report: SkillValidationReport) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_validation_report(report), encoding="utf-8")
    return path


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
