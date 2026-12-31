"""Skill validation orchestration: report checks, hashes, stale detection, execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bioa.skills.contract import SkillContract, SkillContractError
from bioa.skills.registry import SkillRegistry, discover
from bioa.validation.hash_verification import (
    compute_skill_hashes,
    verify_report_datasets,
    verify_report_hashes,
)
from bioa.validation.skill_suites import (
    ValidationExecutionResult,
    has_validation_suite,
    run_validation_suite,
    suite_skills,
)
from bioa.validation.validation_levels import (
    ValidationLevel,
    ValidationStatus,
    level_rank,
    parse_level,
)
from bioa.validation.validation_report import (
    REPORT_STATUS_FAILED,
    REPORT_STATUS_VALIDATED,
    SkillValidationReport,
    ValidationReportError,
    ValidationReviewer,
    ValidationTestRecord,
    load_validation_report,
    report_semantic_errors,
    report_to_dict,
    utc_now_iso,
    validation_report_path,
    write_validation_report,
)


@dataclass
class SkillValidationResult:
    skill_name: str
    status: ValidationStatus
    validation_level: str | None = None
    report_status: str | None = None
    validated_at: str | None = None
    report_path: str | None = None
    issues: list[str] = field(default_factory=list)
    hash_checks: dict[str, Any] | None = None
    execution: dict[str, Any] | None = None
    report: dict[str, Any] | None = None
    skill_found: bool = True
    required_level: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == ValidationStatus.VALID

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "skill_name": self.skill_name,
            "status": self.status.value,
            "validation_level": self.validation_level,
            "report_status": self.report_status,
            "validated_at": self.validated_at,
            "report_path": self.report_path,
            "issues": list(self.issues),
            "ok": self.ok,
            "skill_found": self.skill_found,
        }
        if self.hash_checks is not None:
            data["hash_checks"] = self.hash_checks
        if self.execution is not None:
            data["execution"] = self.execution
        if self.report is not None:
            data["report"] = self.report
        if self.required_level is not None:
            data["required_level"] = self.required_level
        return data


def load_skill_registry(
    settings: Any = None,
    *,
    skills_dir: str | Path | None = None,
    extra_dirs: list[str | Path] | None = None,
) -> SkillRegistry:
    if skills_dir is None:
        if settings is not None:
            skills_dir = settings.skills_dir
            if extra_dirs is None:
                community = getattr(settings, "community_skills_dir", "") or ""
                extra_dirs = [community] if community else []
        else:
            from bioa.core.config import get_settings

            settings = get_settings()
            skills_dir = settings.skills_dir
            community = getattr(settings, "community_skills_dir", "") or ""
            extra_dirs = [community] if community else []
    return discover(skills_dir, extra_dirs=extra_dirs or [])


def validate_skill_report(
    contract: SkillContract,
    *,
    report_path: str | Path | None = None,
) -> SkillValidationResult:
    """Static validation: schema, identity, hashes and stale detection."""
    path = Path(report_path) if report_path is not None else validation_report_path(contract)
    base_kwargs = {
        "skill_name": contract.name,
        "report_path": str(path),
        "hash_checks": {
            "actual": compute_skill_hashes(contract),
        },
    }
    if not path.is_file():
        return SkillValidationResult(
            status=ValidationStatus.NOT_VALIDATED,
            issues=[f"no validation report found at {path}"],
            **base_kwargs,
        )
    try:
        report = load_validation_report(path)
    except ValidationReportError as exc:
        return SkillValidationResult(
            status=ValidationStatus.FAILED,
            issues=[str(exc)],
            **base_kwargs,
        )

    hash_checks = verify_report_hashes(contract, report).to_dict()
    dataset_checks = verify_report_datasets(contract, report)
    hash_checks["datasets"] = dataset_checks.to_dict()
    base_kwargs["hash_checks"] = hash_checks
    base_kwargs.update(
        {
            "validation_level": report.validation_level.value,
            "report_status": report.validation_status,
            "validated_at": report.validated_at,
            "report": report_to_dict(report),
        }
    )

    issues: list[str] = []
    if report.skill_name != contract.name:
        issues.append(
            f"report skill_name {report.skill_name!r} does not match Skill {contract.name!r}"
        )
        return SkillValidationResult(
            status=ValidationStatus.FAILED, issues=issues, **base_kwargs
        )
    if report.skill_version != contract.version:
        issues.append(
            f"report skill_version {report.skill_version!r} != current Skill version "
            f"{contract.version!r} (stale evidence)"
        )
    for mismatch in hash_checks.get("mismatches", []):
        issues.append(
            f"{mismatch['field']} mismatch: report={mismatch['recorded']} "
            f"current={mismatch['actual']} (stale evidence)"
        )
    issues.extend(dataset_checks.issues)
    if issues:
        return SkillValidationResult(
            status=ValidationStatus.STALE, issues=issues, **base_kwargs
        )
    if report.validation_status == REPORT_STATUS_FAILED:
        return SkillValidationResult(
            status=ValidationStatus.FAILED,
            issues=["validation report records validation_status=failed"],
            **base_kwargs,
        )
    return SkillValidationResult(status=ValidationStatus.VALID, **base_kwargs)


def build_validation_report(
    contract: SkillContract,
    execution: ValidationExecutionResult,
    *,
    validated_at: str | None = None,
) -> SkillValidationReport:
    """Create a schema-valid report from a completed validation suite run."""
    hashes = compute_skill_hashes(contract)
    test_records: list[ValidationTestRecord] = []
    for test in execution.tests:
        payload: dict[str, Any] = {
            "id": test.id,
            "status": test.status,
            "description": test.description,
            "checks": test.checks,
        }
        if test.details:
            payload["details"] = test.details
        if test.level is not None:
            payload["level"] = test.level.value
        if test.duration_s is not None:
            payload["duration_s"] = test.duration_s
        test_records.append(ValidationTestRecord.model_validate(payload))
    report = SkillValidationReport(
        schema_version="bioa.skill_validation/v1",
        skill_name=contract.name,
        skill_version=contract.version,
        validation_level=execution.validation_level,
        validation_status=(
            REPORT_STATUS_VALIDATED if execution.passed else REPORT_STATUS_FAILED
        ),
        validated_at=validated_at or utc_now_iso(),
        contract_hash=hashes["contract_hash"],
        entrypoint_hash=hashes["entrypoint_hash"],
        package_hash=hashes["package_hash"],
        test_suite=test_records,
        datasets=execution.datasets,
        expected_results=execution.expected_results,
        observed_results=execution.observed_results,
        tolerances=execution.tolerances,
        environment=execution.environment,
        reviewer=ValidationReviewer(
            type="automated",
            name="BioA validation suite",
            notes="Automated validation; not a human domain-expert review (L4).",
        ),
        notes=execution.notes,
    )
    errors = report_semantic_errors(report)
    if errors:
        raise ValidationReportError(
            "cannot write invalid validation report: " + "; ".join(errors)
        )
    return report


def _apply_minimum_level(
    result: SkillValidationResult, minimum_level: str | ValidationLevel | None
) -> SkillValidationResult:
    """Enforce a caller-requested minimum validation level on a VALID report."""
    if minimum_level is None:
        return result
    required = parse_level(minimum_level)
    result.required_level = required.value
    if result.status == ValidationStatus.VALID:
        actual = result.validation_level
        if actual is None or level_rank(actual) < level_rank(required):
            result.status = ValidationStatus.FAILED
            result.issues.append(
                f"validation level {actual or 'unknown'} is below required "
                f"{required.value}"
            )
    elif result.status == ValidationStatus.NOT_VALIDATED:
        result.issues.append(
            f"required validation level {required.value} not met: Skill has no "
            f"valid validation report"
        )
    return result


def validate_skill(
    skill_name: str,
    *,
    contract: SkillContract | None = None,
    registry: SkillRegistry | None = None,
    settings: Any = None,
    skills_dir: str | Path | None = None,
    report_path: str | Path | None = None,
    execute: bool = False,
    write_report: bool = False,
    work_root: str | Path | None = None,
    minimum_level: str | ValidationLevel | None = None,
) -> SkillValidationResult:
    """Validate a Skill report and optionally execute its validation suite."""
    if minimum_level is not None:
        try:
            minimum_level = parse_level(minimum_level)
        except ValueError as exc:
            return SkillValidationResult(
                skill_name=skill_name,
                status=ValidationStatus.FAILED,
                issues=[str(exc)],
                skill_found=False,
            )
    if contract is None:
        try:
            registry = registry or load_skill_registry(settings, skills_dir=skills_dir)
            contract = registry.get(skill_name)
        except (SkillContractError, OSError, ValueError) as exc:
            return SkillValidationResult(
                skill_name=skill_name,
                status=ValidationStatus.FAILED,
                issues=[str(exc)],
                skill_found=False,
            )
    result = validate_skill_report(contract, report_path=report_path)
    if not execute:
        return _apply_minimum_level(result, minimum_level)

    if not has_validation_suite(contract.name):
        result.status = ValidationStatus.FAILED
        result.issues.append(
            f"no executable validation suite for {contract.name!r}; "
            f"available suites: {suite_skills()}"
        )
        result.execution = {
            "performed": False,
            "passed": False,
            "error": "no validation suite",
        }
        return _apply_minimum_level(result, minimum_level)
    try:
        execution = run_validation_suite(contract, work_root=work_root)
    except Exception as exc:
        result.status = ValidationStatus.FAILED
        result.issues.append(
            f"validation suite execution error: {type(exc).__name__}: {exc}"
        )
        result.execution = {
            "performed": True,
            "passed": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
        return _apply_minimum_level(result, minimum_level)

    execution_dict = execution.to_dict()
    execution_dict["performed"] = True
    result.execution = execution_dict

    if not execution.passed:
        result.status = ValidationStatus.FAILED
        result.issues.extend(execution.errors or ["validation suite failed"])
        return _apply_minimum_level(result, minimum_level)

    if write_report:
        target = Path(report_path) if report_path is not None else validation_report_path(contract)
        try:
            report = build_validation_report(contract, execution)
            write_validation_report(target, report)
        except (ValidationReportError, OSError) as exc:
            result.status = ValidationStatus.FAILED
            result.issues.append(f"failed to write validation report {target}: {exc}")
            return result
        refreshed = validate_skill_report(contract, report_path=target)
        refreshed.execution = result.execution
        return _apply_minimum_level(refreshed, minimum_level)

    if result.status == ValidationStatus.NOT_VALIDATED:
        result.issues.append(
            "validation suite passed for current code, but no validation report is "
            "present; rerun with report writing enabled to record evidence"
        )
    elif result.status == ValidationStatus.STALE:
        result.issues.append(
            "validation suite passed for current code, but the stored validation "
            "report is stale; write a new report to record evidence"
        )
    elif result.status == ValidationStatus.FAILED:
        result.issues.append(
            "validation suite passed for current code, but the stored validation "
            "report is invalid/failed; write a new report to record evidence"
        )
    return _apply_minimum_level(result, minimum_level)


def validate_all_skills(
    *,
    settings: Any = None,
    skills_dir: str | Path | None = None,
) -> list[SkillValidationResult]:
    registry = load_skill_registry(settings, skills_dir=skills_dir)
    return [
        validate_skill(name, contract=registry.get(name))
        for name in registry.names()
    ]


__all__ = [
    "SkillValidationResult",
    "ValidationLevel",
    "ValidationStatus",
    "build_validation_report",
    "load_skill_registry",
    "validate_all_skills",
    "validate_skill",
    "validate_skill_report",
]
