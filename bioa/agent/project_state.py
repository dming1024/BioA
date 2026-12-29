"""Unified project state view and deterministic resume resolution.

BioA already persists project memory, pending proposals, workflow checkpoints
and artifacts in SQLite/files.  This module provides one read-only,
JSON-serialisable aggregation ("project graph" view) plus deterministic
resume resolution for "继续" style requests, without introducing a second
state store.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_RESUME_RE = re.compile(
    r"^\s*(?:请|麻烦)?(?:继续|接着|恢复|回到刚才|回到之前|接着来|"
    r"continue|resume|proceed on|carry on)(?:一下|吧|执行|开始)?"
    r"[\s,，。.!！?？]*(.*)$",
    re.IGNORECASE,
)
_NEW_TASK_MARKERS = (
    "重新开始", "从头", "另一个", "换个分析", "新的分析", "新任务",
    "start over", "from scratch", "new analysis",
)
_WORKFLOW_BAD_STATUSES = frozenset({"partial", "failed", "cancelled"})


@dataclass
class ProjectStateView:
    project_id: str
    data_root: str | None = None
    inputs: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    pending: dict[str, Any] | None = None
    pending_kind: str | None = None
    workflow: dict[str, Any] = field(default_factory=dict)
    last_skill: str | None = None
    last_result_id: str | None = None
    last_summary: dict[str, Any] = field(default_factory=dict)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    resume: dict[str, Any] = field(default_factory=lambda: {"kind": "none"})

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "data_root": self.data_root,
            "inputs": dict(self.inputs),
            "params": dict(self.params),
            "pending": dict(self.pending) if isinstance(self.pending, dict) else None,
            "pending_kind": self.pending_kind,
            "workflow": dict(self.workflow),
            "last_skill": self.last_skill,
            "last_result_id": self.last_result_id,
            "last_summary": dict(self.last_summary),
            "artifacts": list(self.artifacts),
            "resume": dict(self.resume),
        }


def _context_rows(db: Any, project_id: str) -> dict[str, Any]:
    try:
        from bioa.agent.memory import list_project_context

        return {
            row.field_key: row.value_json.get("value") if isinstance(row.value_json, dict) else row.value_json
            for row in list_project_context(db, project_id)
        }
    except Exception:
        return {}


def build_project_state(db: Any, project_id: str) -> ProjectStateView:
    """Collect durable project state into one read-only view."""
    try:
        from bioa.db.models import Project

        project = db.get(Project, project_id)
    except Exception:
        project = None
    memory = _context_rows(db, project_id)
    pending = None
    try:
        from bioa.agent.memory import pending_proposal

        pending = pending_proposal(db, project_id)
    except Exception:
        pending = None
    pending_kind = None
    if isinstance(pending, dict):
        pending_kind = (
            "workflow"
            if pending.get("workflow") or pending.get("skill") == "workflow"
            else "proposal"
        )
    workflow = {
        "id": memory.get("last_workflow_id"),
        "status": memory.get("last_workflow_status"),
        "task_id": memory.get("last_workflow_task_id"),
    }
    inputs = {k.split(":", 1)[1]: v for k, v in memory.items() if k.startswith("input:")}
    params = {k.split(":", 1)[1]: v for k, v in memory.items() if k.startswith("param:")}
    if isinstance(pending, dict) and pending.get("task_id"):
        try:
            from bioa.agent.context import get_context_map

            task_map = get_context_map(db, str(pending["task_id"]))
            for key, row in task_map.items():
                payload = getattr(row, "value_json", None)
                value = payload.get("value") if isinstance(payload, dict) else None
                if isinstance(key, str) and key.startswith("input:"):
                    inputs.setdefault(key.split(":", 1)[1], value)
                elif isinstance(key, str) and key.startswith("param:"):
                    params.setdefault(key.split(":", 1)[1], value)
                elif isinstance(key, str) and not key.startswith("__"):
                    if isinstance(value, str) and value and Path(value).is_file():
                        inputs.setdefault(key, value)
                    else:
                        params.setdefault(key, value)
        except Exception:
            pass
    artifacts: list[dict[str, Any]] = []
    try:
        from bioa.agent.memory import artifact_catalog

        catalog = artifact_catalog(db, project_id) or {}
        for name, meta in sorted(catalog.items()):
            if not isinstance(meta, dict):
                continue
            artifacts.append(
                {
                    "artifact": name,
                    "path": meta.get("path"),
                    "kind": meta.get("kind"),
                    "sha256": meta.get("sha256"),
                    "skill": meta.get("skill"),
                }
            )
    except Exception:
        artifacts = []
    view = ProjectStateView(
        project_id=project_id,
        data_root=getattr(project, "data_root", None) if project is not None else None,
        inputs=inputs,
        params=params,
        pending=pending if isinstance(pending, dict) else None,
        pending_kind=pending_kind,
        workflow=workflow,
        last_skill=memory.get("last_skill"),
        last_result_id=memory.get("last_result_id"),
        last_summary=memory.get("last_summary") if isinstance(memory.get("last_summary"), dict) else {},
        artifacts=artifacts,
    )
    view.resume = resume_decision(view)
    return view


def resume_decision(view: ProjectStateView | dict[str, Any]) -> dict[str, Any]:
    """Deterministic resume priority: pending proposal > workflow checkpoint."""
    if isinstance(view, dict):
        pending = view.get("pending")
        pending_kind = view.get("pending_kind")
        workflow = view.get("workflow") or {}
    else:
        pending = view.pending
        pending_kind = view.pending_kind
        workflow = view.workflow or {}
    if isinstance(pending, dict):
        return {
            "kind": "pending_workflow" if pending_kind == "workflow" else "pending_proposal",
            "skill": pending.get("skill"),
            "task_id": pending.get("task_id"),
            "state": pending.get("state"),
        }
    status = workflow.get("status")
    if status in _WORKFLOW_BAD_STATUSES:
        return {
            "kind": "workflow_checkpoint",
            "workflow_id": workflow.get("id"),
            "status": status,
            "task_id": workflow.get("task_id"),
        }
    return {"kind": "none"}


def is_resume_request(
    content: str | None,
    *,
    pending: dict[str, Any] | None = None,
    registry: Any | None = None,
    workflow_status: str | None = None,
) -> bool:
    """True for short continuation phrases such as "继续" / "继续跑 PCA".

    Never hijacks an explicit different analysis request: if the suffix maps to
    a registered skill other than the pending one, it is treated as a new task.
    """
    text = (content or "").strip()
    if not text:
        return False
    match = _RESUME_RE.match(text)
    if not match:
        return False
    suffix = (match.group(1) or "").strip()
    has_pending = isinstance(pending, dict) and bool(pending)
    has_workflow = workflow_status in _WORKFLOW_BAD_STATUSES
    if not has_pending and not has_workflow:
        return False
    if not suffix:
        return True
    lowered = suffix.lower()
    if any(marker in lowered for marker in _NEW_TASK_MARKERS):
        return False
    if len(suffix) > 40:
        return False
    if registry is not None and has_pending:
        try:
            from bioa.agent.rules import detect_skill

            detected = detect_skill(suffix, registry)
        except Exception:
            detected = None
        pending_skill = str(pending.get("skill") or "")
        if pending.get("workflow") or pending_skill == "workflow":
            if any(k in suffix for k in ("工作流", "workflow", "流程", "继续", "步骤")):
                return True
            if detected:
                return False
            return True
        if detected and pending_skill and detected != pending_skill:
            return False
    return True
