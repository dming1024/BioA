"""DatasetSpec / profile validation (Roadmap Phase 1.6)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from bioa.data.dataset_spec import DatasetSpec, FieldStatus
from bioa.data.profiles import get_profile


class ValidationIssue(BaseModel):
    code: str
    severity: str  # BLOCKER | WARNING | INFO
    message: str
    field: str | None = None


class ValidationReport(BaseModel):
    ok: bool = True
    profile: str | None = None
    issues: list[ValidationIssue] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)

    @property
    def blockers(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.severity == "BLOCKER"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.severity == "WARNING"]


def validate_dataset_spec(
    spec: DatasetSpec,
    target_profile: str | None = None,
    *,
    require_confirmed_critical: bool = True,
) -> ValidationReport:
    issues: list[ValidationIssue] = []
    profile = None
    if target_profile:
        try:
            profile = get_profile(target_profile)
        except KeyError as exc:
            issues.append(ValidationIssue(code="unknown_profile", severity="BLOCKER", message=str(exc)))
    if profile is None and spec.data_type and spec.data_type != "unknown":
        try:
            profile = get_profile(spec.data_type)
        except KeyError:
            profile = None

    if not spec.files:
        issues.append(ValidationIssue(code="no_files", severity="BLOCKER", message="DatasetSpec 未包含任何数据文件"))
    for f in spec.files:
        if not f.path:
            issues.append(ValidationIssue(code="empty_path", severity="BLOCKER", message="文件路径为空"))
        elif f.sha256 is None:
            issues.append(ValidationIssue(code="file_missing_or_unhashable", severity="WARNING", message=f"无法读取或计算哈希：{f.path}", field="files"))

    if profile is not None and profile.kind == "matrix":
        if spec.field_status("expression_scale") == FieldStatus.UNDETERMINED:
            sev = "BLOCKER" if require_confirmed_critical else "WARNING"
            issues.append(ValidationIssue(code="expression_scale_undetermined", severity=sev, message="表达量尺度未确定（counts/tpm/fpkm/logcpm/other）", field="expression_scale"))
        if spec.expression_scale == "tpm" or spec.expression_scale == "fpkm":
            issues.append(ValidationIssue(code="non_count_scale", severity="INFO", message=f"表达尺度为 {spec.expression_scale}，不适用于以 counts 为前提的 DESeq2/edgeR，应使用 limma 等适用方法"))
    if profile is not None and profile.name in {"sample_metadata", "sample_group_table"}:
        if not spec.sample_metadata.get("samples"):
            issues.append(ValidationIssue(code="sample_metadata_missing", severity="WARNING", message="尚未解析样本元数据", field="sample_metadata"))

    pending = spec.requires_confirmation()
    if require_confirmed_critical:
        for field in pending:
            severity = "BLOCKER" if field in ("experimental_design", "expression_scale") and getattr(spec, field) not in (None, {}, []) else "WARNING"
            if spec.field_status(field) == FieldStatus.SYSTEM_INFERRED:
                issues.append(ValidationIssue(code=f"{field}_unconfirmed", severity=severity, message=f"{field} 为系统推断值，需用户确认后才能执行", field=field))

    ok = not any(i.severity == "BLOCKER" for i in issues)
    return ValidationReport(
        ok=ok,
        profile=profile.name if profile else None,
        issues=issues,
        summary={
            "dataset_id": spec.dataset_id,
            "n_files": len(spec.files),
            "field_status": {k: v.status.value for k, v in spec.fields.items()},
            "pending_confirmation": pending,
        },
    )
