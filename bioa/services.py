"""UI-agnostic application services shared by the TUI and the classic CLI.

Every function opens and closes its own SQLAlchemy session so callers (including
background worker threads in the TUI) never share a session across threads.
Returned objects are plain dictionaries/dataclasses, safe to hand to widgets.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import delete, func, select, update

import bioa.db.models  # noqa: F401  register all tables
from bioa.agent.llm import get_llm_provider
from bioa.agent.memory import (
    get_project_value,
    list_project_context,
    list_project_messages,
    pending_proposal,
    upsert_project_field,
)
from bioa.agent.progress import progress_scope
from bioa.core.cancellation import cancellation_scope
from bioa.execution.outputs import OUTPUT_DIR_KEY, configured_output_dir, resolve_output_root
from bioa.execution.workspace import RESULTS_MARKER
from bioa.agent.project_chat import ProjectChatResult, handle_project_chat
from bioa.core.config import Settings, get_settings
from bioa.core.logging import setup_logging
from bioa.db import base as db_base
from bioa.db.base import configure_database
from bioa.db.migrations import migrate_database
from bioa.db.models import (
    AnalysisPlan,
    ApprovalRecord,
    Artifact,
    ContextRevision,
    ConversationMessage,
    DataInspection,
    Execution,
    ExecutionLog,
    Project,
    ProjectContext,
    ProjectContextRevision,
    ProjectFile,
    ProjectMessage,
    ProvenanceRecord,
    ScientificContext,
    Task,
)
from bioa.execution.discovery import discover_project_files
from bioa.execution.paths import combined_roots
from bioa.jobs import (
    JobInfo,
    active_jobs,
    cancel_job,
    clear_jobs,
    get_job,
    list_jobs,
    start_background_turn,
    wait_for_job,
)

DEFAULT_PROJECT_NAME = "default"

VIZ_SLASH_USAGE = (
    "用法：/viz [history|list|restore [版本|previous]|export [svg|png|pdf|tiff]]\n"
    "  /viz history | /viz list          查看当前图表的历史版本\n"
    "  /viz restore [previous|<N>]       恢复到上一版或第 N 版（/viz undo 同上一版）\n"
    "  /viz export [svg|png|pdf|tiff]    导出当前图表（默认 SVG）"
)

_VIZ_EXPORT_FORMATS = frozenset({"svg", "png", "pdf", "tiff"})
_VIZ_PREVIOUS_ALIASES = frozenset({"previous", "prev", "last", "上一版", "上一版本", "上一个"})


def translate_visualization_slash_command(command_text: str) -> dict[str, str]:
    """Translate a ``/viz`` slash command into usage or a turn message.

    Pure and UI-agnostic: returns ``{"action": "usage", "text": ...}`` for
    ``/viz``, ``/viz help`` or invalid arguments, otherwise
    ``{"action": "message", "content": ...}`` where ``content`` is the
    natural-language request handled by the existing conversational
    visualization flow.  Never touches the database, runs R or mutates state.
    """
    text = (command_text or "").strip()
    tokens = text.split()
    if tokens and tokens[0].lower() == "/viz":
        tokens = tokens[1:]
    elif tokens and tokens[0].startswith("/"):
        return {"action": "usage", "text": VIZ_SLASH_USAGE}
    lowered = [token.lower() for token in tokens]
    if not lowered or lowered == ["help"]:
        return {"action": "usage", "text": VIZ_SLASH_USAGE}
    head, rest = lowered[0], lowered[1:]
    if head in ("history", "list") and not rest:
        return {"action": "message", "content": "查看图表历史"}
    if head == "undo":
        if not rest:
            return {"action": "message", "content": "恢复到上一版"}
        return {"action": "usage", "text": VIZ_SLASH_USAGE}
    if head == "restore":
        if not rest:
            return {"action": "message", "content": "恢复到上一版"}
        if len(rest) == 1:
            selector = rest[0]
            if selector in _VIZ_PREVIOUS_ALIASES:
                return {"action": "message", "content": "恢复到上一版"}
            if selector.isdigit() and int(selector) >= 1:
                return {
                    "action": "message",
                    "content": f"恢复到第 {int(selector)} 版",
                }
        return {"action": "usage", "text": VIZ_SLASH_USAGE}
    if head == "export":
        if not rest:
            return {"action": "message", "content": "导出当前图表为 SVG"}
        if len(rest) == 1 and rest[0] in _VIZ_EXPORT_FORMATS:
            return {
                "action": "message",
                "content": f"导出当前图表为 {rest[0].upper()}",
            }
        return {"action": "usage", "text": VIZ_SLASH_USAGE}
    return {"action": "usage", "text": VIZ_SLASH_USAGE}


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
    image: dict[str, Any] | None = None
    usage: dict[str, int] | None = None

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
    migrate_database(db_base.engine)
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


def start_session(data_root: str | None = None) -> ProjectInfo:
    """Create a fresh, blank working session (Claude-style launcher).

    Unlike :func:`resolve_project`, this never resumes an existing project and
    carries no history, context or pending proposals.  The generated internal
    name lets each turn keep its own durable records without asking the user to
    name or bind a project up front.
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = os.urandom(2).hex()
    return create_project(f"session-{stamp}-{suffix}", data_root)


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


def _validate_dir(path: str, *, create: bool = False) -> str:
    resolved = Path(path).expanduser().resolve()
    if create and not resolved.exists():
        try:
            resolved.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValueError(f"无法创建工作目录 {resolved}: {exc}") from exc
    if not resolved.is_dir():
        raise ValueError(f"数据目录不存在或不是目录: {resolved}")
    return str(resolved)


def ensure_working_dir(path: str) -> tuple[str, bool]:
    """Ensure ``path`` is an existing directory, creating it if needed.

    Returns ``(resolved_path, created)`` so callers can tell the user whether a
    new working directory was created.
    """
    resolved = Path(path).expanduser().resolve()
    if resolved.exists() and not resolved.is_dir():
        raise ValueError(f"路径不是目录: {resolved}")
    created = not resolved.exists()
    if created:
        try:
            resolved.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValueError(f"无法创建工作目录 {resolved}: {exc}") from exc
    return str(resolved), created


def set_data_root(
    project_id: str, path: str, *, create: bool = False
) -> ProjectInfo:
    resolved = _validate_dir(path, create=create)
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


def set_output_dir(
    project_id: str,
    path: str | None,
    *,
    relative_to_data_root: bool = True,
) -> ProjectInfo:
    """Set (or clear) the unified results output directory for a project.

    Passing an empty string, ``default`` or ``reset`` clears the custom setting
    and falls back to ``<data_root>/<results_dirname>``.  Relative paths are
    resolved against the project data root by default (or the current working
    directory for CLI ``--output-dir``).
    """
    with db_base.SessionLocal() as db:
        project = db.get(Project, project_id)
        if project is None:
            raise LookupError(f"未找到项目: {project_id}")
        raw = (path or "").strip()
        if raw.lower() in ("", "default", "reset", "auto"):
            delete_output = db.execute(
                select(ProjectContext).where(
                    ProjectContext.project_id == project.id,
                    ProjectContext.field_key == OUTPUT_DIR_KEY,
                )
            ).scalar_one_or_none()
            if delete_output is not None:
                db.delete(delete_output)
                db.flush()
            db.commit()
            db.refresh(project)
            return _project_info(project)
        target = Path(raw).expanduser()
        if not target.is_absolute():
            base = (
                Path(project.data_root)
                if relative_to_data_root and project.data_root
                else Path.cwd()
            )
            target = base / target
        target = target.resolve()
        if target.exists() and not target.is_dir():
            raise ValueError(f"输出路径不是目录: {target}")
        if project.data_root:
            try:
                if target == Path(project.data_root).expanduser().resolve():
                    raise ValueError("结果目录不能与数据目录相同，请使用子目录或独立目录")
            except OSError:
                pass
        target.mkdir(parents=True, exist_ok=True)
        marker = target / RESULTS_MARKER
        try:
            if not marker.exists():
                marker.write_text("BioA results directory\n", encoding="utf-8")
        except OSError:
            pass
        upsert_project_field(
            db,
            project_id=project.id,
            key=OUTPUT_DIR_KEY,
            value=str(target),
            status="user_confirmed",
            source="user_text",
            evidence=str(target),
        )
        db.commit()
        db.refresh(project)
        return _project_info(project)


# Convenient aliases for callers/tests that use alternative naming.
set_results_dir = set_output_dir
set_output_directory = set_output_dir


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
        explicit_output = configured_output_dir(db, project.id, cfg)
        try:
            output_root = resolve_output_root(db, project, cfg, create=False)
        except Exception:
            output_root = None
        token_usage = get_project_value(db, project.id, "token_usage")
        if not isinstance(token_usage, dict):
            token_usage = {}
        token_usage = {
            "prompt_tokens": int(token_usage.get("prompt_tokens") or 0),
            "completion_tokens": int(token_usage.get("completion_tokens") or 0),
            "total_tokens": int(token_usage.get("total_tokens") or 0),
            "calls": int(token_usage.get("calls") or 0),
        }
        return {
            "project": {
                "id": project.id,
                "name": project.name,
                "data_root": project.data_root,
                "output_dir": str(output_root) if output_root is not None else None,
                "output_dir_custom": bool(explicit_output),
                "token_usage": token_usage,
            },
            "output_dir": str(output_root) if output_root is not None else None,
            "output_dir_custom": bool(explicit_output),
            "files": files,
            "context": context,
            "artifacts": artifacts,
            "tasks": tasks,
            "pending": pending,
            "token_usage": token_usage,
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


def _snapshot(
    result: ProjectChatResult, *, usage: dict[str, int] | None = None
) -> TurnResult:
    execution = result.execution
    summary = None
    if isinstance(execution, dict):
        summary = execution.get("summary")
    payload = getattr(result.assistant, "payload_json", None)
    image = None
    if isinstance(payload, dict):
        candidate = payload.get("image")
        if isinstance(candidate, dict) and candidate.get("path"):
            image = dict(candidate)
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
        image=image,
        usage=dict(usage) if usage and any(usage.values()) else None,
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
    progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: Any | None = None,
) -> TurnResult:
    """Run one conversational turn. Safe to call from a worker thread.

    ``progress`` receives small structured events describing what the agent is
    doing; UI layers (TUI/CLI) render them live while the turn is running.
    """
    cfg = settings or get_settings()
    provider = llm if llm is not None else get_llm_provider(cfg)
    usage_totals = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "calls": 0,
    }

    def _forward_progress(event: dict[str, Any]) -> None:
        if isinstance(event, dict) and event.get("type") == "usage":
            usage_totals["prompt_tokens"] += max(0, int(event.get("prompt_tokens") or 0))
            usage_totals["completion_tokens"] += max(
                0, int(event.get("completion_tokens") or 0)
            )
            usage_totals["total_tokens"] += max(0, int(event.get("total_tokens") or 0))
            usage_totals["calls"] += 1
        if progress is not None:
            progress(event)

    with db_base.SessionLocal() as db:
        project = db.get(Project, project_id)
        if project is None:
            raise LookupError(f"未找到项目: {project_id}")
        with progress_scope(_forward_progress), cancellation_scope(cancel_event):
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
        if any(usage_totals.values()):
            previous = get_project_value(db, project_id, "token_usage")
            previous = previous if isinstance(previous, dict) else {}
            merged = {
                key: int(previous.get(key) or 0) + int(usage_totals[key])
                for key in (
                    "prompt_tokens",
                    "completion_tokens",
                    "total_tokens",
                    "calls",
                )
            }
            upsert_project_field(
                db,
                project_id=project_id,
                key="token_usage",
                value=merged,
                status="agent_inferred",
                source="llm_usage",
                evidence=f"prompt={usage_totals['prompt_tokens']} completion={usage_totals['completion_tokens']}",
            )
            db.flush()
        snapshot = _snapshot(result, usage=usage_totals)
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


# ---------------------------------------------------------------------------
# Project cleanup: delete / reset
# ---------------------------------------------------------------------------

@dataclass
class ProjectCleanupPreview:
    project_id: str
    name: str
    data_root: str | None
    messages: int
    tasks: int
    artifacts: int
    contexts: int
    project_files: int
    pending: bool
    workspace_path: str | None
    workspace_exists: bool
    input_history_path: str | None
    input_history_exists: bool
    results_path: str | None
    results_exists: bool


@dataclass
class ProjectCleanupResult:
    action: str
    project_id: str
    project_name: str
    data_root: str | None
    removed_messages: int = 0
    removed_tasks: int = 0
    removed_artifacts: int = 0
    removed_contexts: int = 0
    removed_files: int = 0
    removed_paths: list[str] = field(default_factory=list)
    removed_results_dir: str | None = None
    preserved_results_dir: str | None = None
    warnings: list[str] = field(default_factory=list)


def _safe_project_token(project_id: str) -> str:
    return "".join(ch for ch in str(project_id) if ch.isalnum() or ch in "-_")


def input_history_file(settings: Settings, project_id: str) -> Path | None:
    """Location of the per-project composer input history JSON file."""
    safe = _safe_project_token(project_id)
    if not safe:
        return None
    return Path(settings.data_dir) / "input_history" / f"{safe}.json"


def _project_workspace_dir(settings: Settings, project_id: str) -> Path | None:
    safe = _safe_project_token(project_id)
    if not safe:
        return None
    try:
        base = (Path(settings.data_dir) / "workspaces").resolve()
        target = (base / safe).resolve()
    except OSError:
        return None
    if target == base:
        return None
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


def _project_results_dir(
    db,
    settings: Settings,
    data_root: str | None,
    *,
    project: Project | None = None,
) -> Path | None:
    """Resolve the user-facing results directory for cleanup previews."""
    try:
        if project is not None:
            root = resolve_output_root(db, project, settings, create=False)
            if root is not None:
                if data_root:
                    try:
                        if root.resolve() == Path(data_root).expanduser().resolve():
                            return None
                    except OSError:
                        return None
                return root.resolve()
        if not data_root:
            return None
        root = Path(data_root).expanduser().resolve()
        results = (root / settings.results_dirname).resolve()
    except OSError:
        return None
    if results == root:
        return None
    try:
        results.relative_to(root)
    except ValueError:
        return None
    return results


def _resolve_cleanup_project(db, key: str | None) -> Project:
    if key:
        project = _find_project(db, key)
        if project is None:
            raise LookupError(f"未找到项目: {key}")
        return project
    project = db.execute(
        select(Project).order_by(Project.updated_at.desc()).limit(1)
    ).scalar_one_or_none()
    if project is None:
        raise LookupError("尚未创建任何项目")
    return project


def _preview_cleanup(db, project: Project, settings: Settings) -> ProjectCleanupPreview:
    task_ids = [
        tid
        for (tid,) in db.execute(
            select(Task.id).where(Task.project_id == project.id)
        ).all()
    ]
    messages = db.scalar(
        select(func.count())
        .select_from(ProjectMessage)
        .where(ProjectMessage.project_id == project.id)
    ) or 0
    tasks = len(task_ids)
    artifacts = 0
    if task_ids:
        artifacts = db.scalar(
            select(func.count())
            .select_from(Artifact)
            .where(Artifact.task_id.in_(task_ids))
        ) or 0
    contexts = db.scalar(
        select(func.count())
        .select_from(ProjectContext)
        .where(ProjectContext.project_id == project.id)
    ) or 0
    project_files = db.scalar(
        select(func.count())
        .select_from(ProjectFile)
        .where(ProjectFile.project_id == project.id)
    ) or 0
    workspace = _project_workspace_dir(settings, project.id)
    history = input_history_file(settings, project.id)
    results = _project_results_dir(db, settings, project.data_root, project=project)
    return ProjectCleanupPreview(
        project_id=project.id,
        name=project.name,
        data_root=project.data_root,
        messages=int(messages),
        tasks=int(tasks),
        artifacts=int(artifacts),
        contexts=int(contexts),
        project_files=int(project_files),
        pending=bool(pending_proposal(db, project.id)),
        workspace_path=str(workspace) if workspace is not None else None,
        workspace_exists=bool(workspace is not None and workspace.exists()),
        input_history_path=str(history) if history is not None else None,
        input_history_exists=bool(history is not None and history.is_file()),
        results_path=str(results) if results is not None else None,
        results_exists=bool(results is not None and results.exists()),
    )


def project_cleanup_preview(
    key: str | None = None,
    settings: Settings | None = None,
) -> ProjectCleanupPreview:
    """Return counts and filesystem paths that a delete/reset would affect."""
    cfg = settings or get_settings()
    with db_base.SessionLocal() as db:
        project = _resolve_cleanup_project(db, key)
        return _preview_cleanup(db, project, cfg)


def _delete_project_records(db, project_id: str, *, keep_project: bool) -> None:
    task_ids = [
        tid
        for (tid,) in db.execute(
            select(Task.id).where(Task.project_id == project_id)
        ).all()
    ]
    if task_ids:
        execution_ids = select(Execution.id).where(Execution.task_id.in_(task_ids))
        db.execute(
            delete(ExecutionLog).where(ExecutionLog.execution_id.in_(execution_ids))
        )
        for model in (
            ProvenanceRecord,
            Artifact,
            Execution,
            ApprovalRecord,
            AnalysisPlan,
            ConversationMessage,
            ContextRevision,
            ScientificContext,
            DataInspection,
        ):
            db.execute(delete(model).where(model.task_id.in_(task_ids)))
    db.execute(
        delete(ProjectMessage).where(ProjectMessage.project_id == project_id)
    )
    db.execute(
        delete(ProjectContextRevision).where(
            ProjectContextRevision.project_id == project_id
        )
    )
    db.execute(
        delete(ProjectContext).where(ProjectContext.project_id == project_id)
    )
    db.execute(delete(ProjectFile).where(ProjectFile.project_id == project_id))
    db.execute(delete(Task).where(Task.project_id == project_id))
    if not keep_project:
        db.execute(delete(Project).where(Project.id == project_id))


def _remove_path(path: Path, result: ProjectCleanupResult) -> bool:
    """Remove a file/directory created by BioA, recording warnings on failure."""
    if not path.exists() and not path.is_symlink():
        return False
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        else:
            shutil.rmtree(path)
        result.removed_paths.append(str(path))
        return True
    except OSError as exc:
        result.warnings.append(f"无法删除 {path}: {exc}")
        return False


def _cleanup_app_files(
    preview: ProjectCleanupPreview,
    settings: Settings,
    result: ProjectCleanupResult,
    *,
    purge_results: bool,
) -> None:
    if preview.input_history_path:
        _remove_path(Path(preview.input_history_path), result)
    if preview.workspace_path:
        _remove_path(Path(preview.workspace_path), result)
    results = Path(preview.results_path) if preview.results_path else None
    if results is not None and results.exists():
        # Never delete the raw data directory itself, even if it was somehow
        # recorded as results_path.
        data_root = Path(preview.data_root).expanduser().resolve() if preview.data_root else None
        if data_root is not None and results.resolve() == data_root:
            return
        if purge_results:
            before = len(result.removed_paths)
            if _remove_path(results, result):
                result.removed_results_dir = str(results)
                if len(result.removed_paths) > before:
                    result.removed_paths.pop()
        else:
            result.preserved_results_dir = str(results)


def delete_project(
    key: str,
    *,
    settings: Settings | None = None,
    purge_results: bool = False,
) -> ProjectCleanupResult:
    """Delete a project and all BioA records for it.

    Original files in ``data_root`` are never touched. The generated
    ``<data_root>/<results_dirname>`` directory is only removed when
    ``purge_results=True``.
    """
    cfg = settings or get_settings()
    with db_base.SessionLocal() as db:
        project = _resolve_cleanup_project(db, key)
        preview = _preview_cleanup(db, project, cfg)
        _delete_project_records(db, project.id, keep_project=False)
        db.commit()
    result = ProjectCleanupResult(
        action="delete",
        project_id=preview.project_id,
        project_name=preview.name,
        data_root=preview.data_root,
        removed_messages=preview.messages,
        removed_tasks=preview.tasks,
        removed_artifacts=preview.artifacts,
        removed_contexts=preview.contexts,
        removed_files=preview.project_files,
    )
    _cleanup_app_files(preview, cfg, result, purge_results=purge_results)
    return result


def reset_project(
    key: str | None = None,
    *,
    settings: Settings | None = None,
    purge_results: bool = False,
) -> ProjectCleanupResult:
    """Clear a project's history, context, tasks and artifacts records.

    The project itself and its bound ``data_root`` are preserved. Original
    data files are never touched; generated results are kept unless
    ``purge_results=True``.
    """
    cfg = settings or get_settings()
    with db_base.SessionLocal() as db:
        project = _resolve_cleanup_project(db, key)
        preview = _preview_cleanup(db, project, cfg)
        project_id = project.id
        data_root = project.data_root
        _delete_project_records(db, project_id, keep_project=True)
        if data_root:
            upsert_project_field(
                db,
                project_id=project_id,
                key="data_root",
                value=data_root,
                status="user_confirmed",
                source="project_reset",
                evidence=data_root,
            )
        db.execute(
            update(Project)
            .where(Project.id == project_id)
            .values(updated_at=datetime.now(timezone.utc))
        )
        db.commit()
    result = ProjectCleanupResult(
        action="reset",
        project_id=preview.project_id,
        project_name=preview.name,
        data_root=preview.data_root,
        removed_messages=preview.messages,
        removed_tasks=preview.tasks,
        removed_artifacts=preview.artifacts,
        removed_contexts=preview.contexts,
        removed_files=preview.project_files,
    )
    _cleanup_app_files(preview, cfg, result, purge_results=purge_results)
    return result
