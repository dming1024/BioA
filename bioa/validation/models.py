"""Scientific QC models (Roadmap Phase 3)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field


class QCIssue(BaseModel):
    code: str
    severity: str  # BLOCKER | WARNING | INFO
    message: str
    field: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class QCReport(BaseModel):
    stage: str  # pre_analysis | post_analysis
    issues: list[QCIssue] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @property
    def blockers(self) -> list[QCIssue]:
        return [i for i in self.issues if i.severity == "BLOCKER"]

    @property
    def warnings(self) -> list[QCIssue]:
        return [i for i in self.issues if i.severity == "WARNING"]

    @property
    def infos(self) -> list[QCIssue]:
        return [i for i in self.issues if i.severity == "INFO"]

    @property
    def ok(self) -> bool:
        return not self.blockers

    def add(self, code: str, severity: str, message: str, *, field: str | None = None,
            **details: Any) -> None:
        self.issues.append(QCIssue(code=code, severity=severity, message=message, field=field, details=details))

    def codes(self, severity: str | None = None) -> set[str]:
        return {i.code for i in self.issues if severity is None or i.severity == severity}

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "ok": self.ok,
            "issues": [i.model_dump() for i in self.issues],
            "metrics": self.metrics,
            "created_at": self.created_at,
        }

    def summary_text(self) -> str:
        lines: list[str] = []
        for sev, label in (("BLOCKER", "阻断"), ("WARNING", "警告"), ("INFO", "提示")):
            items = [i for i in self.issues if i.severity == sev]
            for item in items:
                lines.append(f"[{label}] {item.message}")
        return "\n".join(lines)
