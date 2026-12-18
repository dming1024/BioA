"""UI-agnostic application services shared by the TUI and the classic CLI.

Every function opens and closes its own SQLAlchemy session so callers (including
background worker threads in the TUI) never share a session across threads.
Returned objects are plain dictionaries/dataclasses, safe to hand to widgets.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select

import bioa.db.models  # noqa: F401  register all tables
from bioa.agent.llm import get_llm_provider
from bioa.agent.memory import (
    list_project_context,
    list_project_messages,
    pending_proposal,
    upsert_project_field,
)
from bioa.agent.project_chat import ProjectChatResult, handle_project_chat
from bioa.core.config import Settings, get_settings
from bioa.core.logging import setup_logging
from bioa.db import base as db_base
from bioa.db.base import Base, configure_database
from bioa.db.models import Artifact, Project, Task
from bioa.execution.discovery import discover_project_files
from bioa.execution.paths import combined_roots

DEFAULT_PROJECT_NAME = "default"


@dataclass
class ProjectInfo:
    id: str
    name: str
    data_root: str | None
    created_at: str
    updated_at: str

    @property
    def label(self) -> str:
        return f"{self.name} ({self.id[:8]})"


@dataclass
class TurnResult:
    project_id: str
    state: str
    intent: str
    action: str
    skill: str | None
    task_id: str | None
    message_type: str
    assistant: str
    question: str | None = None
    missing_fields: list[str] = field(default_factory=list)
    proposal: dict[str, Any] | None = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    execution: dict[str, Any] | None = None
    degraded: bool = False
    note: str | None = None

    @property
    def execution_ok(self) -> bool | None:
        if not self.execution:
            return None
        return bool(self.execution.get("ok"))

    @property
    def awaiting_approval(self) -> bool:
        return self.state == "awaiting_execution_approval" and bool(self.proposal)


@dataclass
class HistoryEntry:
    role: str
    message_type: str
    content: str
    payload: dict[str, Any] | None
    created_at: str
    task_id: str | None = None


def init_runtime(settings: Settings | None = None) -> Settings:
    """Prepare data dirs, logging, database binding and schema."""
    cfg = settings or get_settings()
    os.makedirs(cfg.data_dir, exist_ok=True)
    if cfg.env != "test":
        setup_logging(cfg.log_level, os.path.join(cfg.data_dir, "logs"))
    configure_database(cfg)
    Base.metadata.create_all(db_base.engine)
    return cfg


def _iso(value: datetime | None) -> str:
    return value.isoformat() if value else ""


def _project_info(project: Project) -> ProjectInfo:
    return ProjectInfo(
        id=project.id,
        name=project.name,
        data_root=project.data_root,
        created_at=_iso(project.created_at),
        updated_at=_iso(project.updated_at),
    )


def _find_project(db, key: str) -> Project | None:
    project = db.get(Project, key)
    if project is not None:
        return project
    rows = list(
        db.execute(
            select(Project).where(Project.name == key).order_by(Project.updated_at)
        ).scalars()
    )
    if rows:
        return rows[-1]
    return None


def list_projects() -> list[ProjectInfo]:
    with db_base.SessionLocal() as db:
        rows = list(
            db.execute(select(Project).order_by(Project.updated_at.desc())).scalars()
        )
        return [_project_info(p) for p in rows]


def latest_project() -> ProjectInfo | None:
    with db_base.SessionLocal() as db:
        row = db.execute(
            select(Project).order_by(Project.updated_at.desc()).limit(1)
        ).scalar_one_or_none()
        return _project_info(row) if row else None


def create_project(name: str, data_root: str | None = None) -> ProjectInfo:
    name = name.strip()
    if not name:
        raise ValueError("项目名不能为空")
    resolved_root = _validate_dir(data_root) if data_root else None
    with db_base.SessionLocal() as db:
        project = Project(name=name, description=None, data_root=resolved_root)
        db.add(project)
        db.flush()
        if resolved_root:
            upsert_project_field(
                db,
                project_id=project.id,
                key="data_root",
                value=resolved_root,
                status="user_confirmed",
                source="project_create",
                evidence=resolved_root,
            )
        db.commit()
        db.refresh(project)
        return _project_info(project)


def resolve_project(
    key: str | None = None,
    *,
    create_missing: bool = True,
    data_root: str | None = None,
    new: bool = False,
) -> ProjectInfo:
    """Resolve a project by id/name, otherwise latest, otherwise ``default``.

    ``BioA`` with no arguments always lands in a usable project: it resumes the
    most recently active one or creates ``default`` on first launch.
    """
    with db_base.SessionLocal() as db:
        project: Project | None = None
        if key and not new:
            project = _find_project(db, key)
            if project is None and not create_missing:
                raise LookupError(f"未找到项目: {key}")
        if project is None and not key and not new:
            project = db.execute(
                select(Project).order_by(Project.updated_at.desc()).limit(1)
            ).scalar_one_or_none()
        if project is None:
            name = key or DEFAULT_PROJECT_NAME
            resolved_root = _validate_dir(data_root) if data_root else None
            project = Project(name=name, description=None, data_root=resolved_root)
            db.add(project)
            db.flush()
            if resolved_root:
                upsert_project_field(
                    db,
                    project_id=project.id,
                    key="data_root",
                    value=resolved_root,
                    status="user_confirmed",
                    source="project_create",
                    evidence=resolved_root,
                )
        elif data_root:
            resolved_root = _validate_dir(data_root)
            project.data_root = resolved_root
            upsert_project_field(
                db,
                project_id=project.id,
                key="data_root",
                value=resolved_root,
                status="user_confirmed",
                source="user_text",
                evidence=resolved_root,
            )
        db.commit()
        db.refresh(project)
        return _project_info(project)


def _validate_dir(path: str) -> str:
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_dir():
        raise ValueError(f"数据目录不存在或不是目录: {resolved}")
    return str(resolved)


def set_data_root(project_id: str, path: str) -> ProjectInfo:
    resolved = _validate_dir(path)
    with db_base.SessionLocal() as db:
        project = db.get(Project, project_id)
        if project is None:
            raise LookupError(f"未找到项目: {project_id}")
        project.data_root = resolved
        upsert_project_field(
            db,
            project_id=project.id,
            key="data_root",
            value=resolved,
            status="user_confirmed",
            source="user_text",
            evidence=resolved,
        )
        db.commit()
        db.refresh(project)
        return _project_info(project)


def _project_files(db, project: Project, settings: Settings) -> list[dict[str, Any]]:
    if not project.data_root:
        return []
    root = Path(project.data_root).expanduser()
    if not root.is_dir():
        return []
    roots = combined_roots(project.data_root, settings.allowed_root_list())
    try:
        files = discover_project_files(db, project, roots)
    except Exception:  # discovery must never break the UI
        return []
    simplified = []
    for item in files:
        simplified.append(
            {
                "name": item.get("name")
                or Path(str(item.get("path", ""))).name,
                "path": item.get("path"),
                "role": item.get("role"),
                "file_format": item.get("file_format"),
                "size_bytes": item.get("size_bytes", 0),
                "columns": item.get("columns", []),
            }
        )
    return simplified


def project_view(project_id: str, settings: Settings | None = None) -> dict[str, Any]:
    """Everything the sidebar/classic commands need, as plain data."""
    cfg = settings or get_settings()
    with db_base.SessionLocal() as db:
        project = db.get(Project, project_id)
        if project is None:
            raise LookupError(f"未找到项目: {project_id}")
        files = _project_files(db, project, cfg)
        context = [
            {
                "key": row.field_key,
                "value": (row.value_json or {}).get("value"),
                "status": row.status,
                "source": row.source,
                "version": row.version,
            }
            for row in list_project_context(db, project.id)
        ]
        artifacts = [
            {
                "kind": a.kind,
                "artifact": (a.meta_json or {}).get("artifact", "?"),
                "path": a.path,
                "size_bytes": a.size_bytes,
                "created_at": _iso(a.created_at),
            }
            for a in db.execute(
                select(Artifact)
                .join(Task, Task.id == Artifact.task_id)
                .where(Task.project_id == project.id)
                .order_by(Artifact.created_at)
            ).scalars()
        ]
        tasks = [
            {
                "id": t.id,
                "state": t.state,
                "skill": t.analysis_type,
                "title": t.title,
                "created_at": _iso(t.created_at),
            }
            for t in db.execute(
                select(Task)
                .where(Task.project_id == project.id)
                .order_by(Task.created_at)
            ).scalars()
        ]
        pending = _pending_payload(db, project.id)
        return {
            "project": {
                "id": project.id,
                "name": project.name,
                "data_root": project.data_root,
            },
            "files": files,
            "context": context,
            "artifacts": artifacts,
            "tasks": tasks,
            "pending": pending,
            "llm": {
                "enabled": cfg.llm_enabled,
                "model": cfg.model_label,
                "provider": cfg.llm_provider,
            },
        }


def _pending_payload(db, project_id: str) -> dict[str, Any] | None:
    pending = pending_proposal(db, project_id)
    if not pending:
        return None
    task = db.get(Task, pending["task_id"])
    if task is None or task.state != "awaiting_execution_approval":
        return None
    proposal = None
    for msg in reversed(list_project_messages(db, project_id)):
        if (
            msg.message_type == "approval_request"
            and msg.task_id == task.id
            and isinstance(msg.payload_json, dict)
        ):
            proposal = msg.payload_json.get("proposal")
            break
    if proposal is None:
        return None
    return {
        "task_id": pending["task_id"],
        "skill": pending["skill"],
        "proposal": proposal,
    }


def history(project_id: str, limit: int = 60) -> list[HistoryEntry]:
    with db_base.SessionLocal() as db:
        rows = list_project_messages(db, project_id, limit=None)
        if limit and len(rows) > limit:
            rows = rows[-limit:]
        return [
            HistoryEntry(
                role=m.role,
                message_type=m.message_type,
                content=m.content,
                payload=m.payload_json if isinstance(m.payload_json, dict) else None,
                created_at=_iso(m.created_at),
                task_id=m.task_id,
            )
            for m in rows
        ]


def _snapshot(result: ProjectChatResult) -> TurnResult:
    execution = result.execution
    summary = None
    if isinstance(execution, dict):
        summary = execution.get("summary")
    return TurnResult(
        project_id=result.project_id,
        state=result.state,
        intent=result.intent,
        action=result.action,
        skill=result.skill,
        task_id=result.task_id,
        message_type=result.assistant.message_type,
        assistant=result.assistant.content,
        question=result.question,
        missing_fields=list(result.missing_fields),
        proposal=result.proposal,
        artifacts=list(result.artifacts or []),
        execution=execution,
        degraded=result.degraded,
        note=result.note,
    )


def send_message(
    project_id: str,
    *,
    content: str | None = None,
    action: str = "message",
    attachments: dict[str, str] | None = None,
    explicit_skill: str | None = None,
    settings: Settings | None = None,
    llm: Any | None = None,
) -> TurnResult:
    """Run one conversational turn. Safe to call from a worker thread."""
    cfg = settings or get_settings()
    provider = llm if llm is not None else get_llm_provider(cfg)
    with db_base.SessionLocal() as db:
        project = db.get(Project, project_id)
        if project is None:
            raise LookupError(f"未找到项目: {project_id}")
        result = handle_project_chat(
            db,
            project,
            content=content,
            action=action,
            attachments=dict(attachments or {}),
            explicit_skill=explicit_skill,
            settings=cfg,
            llm=provider,
        )
        snapshot = _snapshot(result)
        project = db.get(Project, project_id)
        if project is not None:
            # Touch updated_at so "latest project" follows active work.
            project.updated_at = datetime.now(timezone.utc)
            db.commit()
        return snapshot


def format_artifact_line(item: dict[str, Any]) -> str:
    size = item.get("size_bytes") or 0
    return f"[{item.get('kind', '?')}] {item.get('artifact', '?')}  {item.get('path', '')} ({size} bytes)"


def shorten_path(path: str | None, width: int = 60) -> str:
    if not path:
        return "（未设置）"
    if len(path) <= width:
        return path
    parts = Path(path).parts
    if len(parts) <= 2:
        return "…" + path[-(width - 1) :]
    return str(Path(parts[0]) / "…" / Path(*parts[-2:]))
