"""Project-level durable memory, conversation history and artifact catalog.

This is the substrate for *continuous analysis*: scientific facts, inherited
parameters/inputs, summaries and artifact references survive across tasks and
across process restarts (stored in SQLite). Every project-context write keeps
a revision trail, mirroring task-level ``ScientificContext`` semantics.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from bioa.db.models import (
    Artifact,
    ProjectContext,
    ProjectContextRevision,
    ProjectMessage,
    Task,
)
from bioa.execution.workspace import sha256_file
from bioa.skills.contract import ArtifactInfo


def list_project_context(db: Session, project_id: str) -> list[ProjectContext]:
    stmt = (
        select(ProjectContext)
        .where(ProjectContext.project_id == project_id)
        .order_by(ProjectContext.field_key)
    )
    return list(db.execute(stmt).scalars())


def get_project_context_map(db: Session, project_id: str) -> dict[str, ProjectContext]:
    return {row.field_key: row for row in list_project_context(db, project_id)}


def get_project_value(
    db: Session, project_id: str, key: str, default: Any = None
) -> Any:
    row = db.execute(
        select(ProjectContext).where(
            ProjectContext.project_id == project_id,
            ProjectContext.field_key == key,
        )
    ).scalar_one_or_none()
    if row is None or not row.value_json:
        return default
    return row.value_json.get("value", default)


def upsert_project_field(
    db: Session,
    *,
    project_id: str,
    key: str,
    value: Any,
    status: str = "user_confirmed",
    source: str | None = "project_context",
    evidence: str | None = None,
) -> ProjectContext:
    new_value_json = {"value": value}
    row = db.execute(
        select(ProjectContext).where(
            ProjectContext.project_id == project_id,
            ProjectContext.field_key == key,
        )
    ).scalar_one_or_none()

    if row is None:
        row = ProjectContext(
            project_id=project_id,
            field_key=key,
            value_json=new_value_json,
            status=status,
            source=source,
            evidence_text=evidence,
            version=1,
        )
        db.add(row)
        db.add(
            ProjectContextRevision(
                project_id=project_id,
                field_key=key,
                prev_value_json=None,
                new_value_json=new_value_json,
                prev_status=None,
                new_status=status,
                source=source,
                evidence_text=evidence,
                version=1,
            )
        )
        db.flush()
        return row

    prev_value_json = row.value_json
    prev_status = row.status
    value_changed = prev_value_json != new_value_json
    status_changed = prev_status != status
    row.value_json = new_value_json
    row.status = status
    row.source = source
    row.evidence_text = evidence
    if value_changed or status_changed:
        row.version = (row.version or 1) + 1
        db.add(
            ProjectContextRevision(
                project_id=project_id,
                field_key=key,
                prev_value_json=prev_value_json,
                new_value_json=new_value_json,
                prev_status=prev_status,
                new_status=status,
                source=source,
                evidence_text=evidence,
                version=row.version,
            )
        )
    db.flush()
    return row


def delete_project_field(db: Session, project_id: str, key: str) -> None:
    row = db.execute(
        select(ProjectContext).where(
            ProjectContext.project_id == project_id,
            ProjectContext.field_key == key,
        )
    ).scalar_one_or_none()
    if row is not None:
        db.delete(row)
        db.flush()


# --- messages -----------------------------------------------------------------


def add_project_message(
    db: Session,
    *,
    project_id: str,
    role: str,
    message_type: str,
    content: str,
    task_id: str | None = None,
    payload: dict | None = None,
) -> ProjectMessage:
    message = ProjectMessage(
        project_id=project_id,
        task_id=task_id,
        role=role,
        message_type=message_type,
        content=content,
        payload_json=payload,
    )
    db.add(message)
    db.flush()
    db.refresh(message)
    return message


def list_project_messages(
    db: Session, project_id: str, limit: int | None = None
) -> list[ProjectMessage]:
    stmt = (
        select(ProjectMessage)
        .where(ProjectMessage.project_id == project_id)
        .order_by(ProjectMessage.created_at)
    )
    rows = list(db.execute(stmt).scalars())
    if limit is not None and len(rows) > limit:
        rows = rows[-limit:]
    return rows


# --- artifacts ----------------------------------------------------------------


def _artifact_logical_name(artifact: Artifact) -> str | None:
    meta = artifact.meta_json or {}
    name = meta.get("artifact")
    return name if isinstance(name, str) else None


def list_project_artifacts(
    db: Session, project_id: str, *, logical: str | None = None
) -> list[Artifact]:
    stmt = (
        select(Artifact)
        .join(Task, Task.id == Artifact.task_id)
        .where(Task.project_id == project_id)
        .order_by(Artifact.created_at)
    )
    rows = list(db.execute(stmt).scalars())
    if logical is not None:
        rows = [a for a in rows if _artifact_logical_name(a) == logical]
    return rows


def latest_artifact(
    db: Session, project_id: str, logical: str
) -> Artifact | None:
    rows = list_project_artifacts(db, project_id, logical=logical)
    for artifact in reversed(rows):
        if artifact.kind != "log" and artifact.path:
            return artifact
    return None


def artifact_catalog(db: Session, project_id: str) -> dict[str, dict[str, Any]]:
    """Latest artifact per logical name (excluding log artifacts)."""
    catalog: dict[str, dict[str, Any]] = {}
    for artifact in list_project_artifacts(db, project_id):
        if artifact.kind == "log":
            continue
        name = _artifact_logical_name(artifact)
        if not name:
            continue
        catalog[name] = {
            "artifact_id": artifact.id,
            "artifact": name,
            "kind": artifact.kind,
            "path": artifact.path,
            "sha256": artifact.sha256,
            "size_bytes": artifact.size_bytes,
            "task_id": artifact.task_id,
            "created_at": artifact.created_at.isoformat()
            if isinstance(artifact.created_at, datetime)
            else str(artifact.created_at),
            "meta": artifact.meta_json or {},
        }
    return catalog


def resolve_artifact_reference(
    db: Session, project_id: str, value: str
) -> Artifact | None:
    """Resolve ``artifact:<id>`` or ``latest:<logical>`` within a project."""
    if not isinstance(value, str):
        return None
    if value.startswith("artifact:"):
        artifact_id = value.split(":", 1)[1].strip()
        artifact = db.get(Artifact, artifact_id)
        if artifact is None:
            return None
        owner = db.get(Task, artifact.task_id)
        if owner is None or owner.project_id != project_id:
            return None
        return artifact
    if value.startswith("latest:"):
        logical = value.split(":", 1)[1].strip()
        return latest_artifact(db, project_id, logical)
    return None


def record_run_artifacts_in_memory(
    db: Session,
    *,
    project_id: str,
    task_id: str,
    skill: str,
    artifacts: list[ArtifactInfo],
    workspace,
) -> dict[str, dict[str, Any]]:
    """Persist latest artifact references for a completed run."""
    recorded: dict[str, dict[str, Any]] = {}
    for info in artifacts:
        abs_path = (workspace / info.path).resolve()
        artifact = db.execute(
            select(Artifact)
            .where(
                Artifact.task_id == task_id,
                Artifact.sha256 == info.sha256,
                Artifact.kind == info.kind,
                Artifact.path == str(abs_path),
            )
            .order_by(Artifact.created_at.desc())
        ).scalars().first()
        if artifact is None:
            continue
        entry = {
            "artifact_id": artifact.id,
            "artifact": info.artifact,
            "kind": info.kind,
            "path": str(abs_path),
            "sha256": info.sha256,
            "task_id": task_id,
            "skill": skill,
        }
        recorded[info.artifact] = entry
        upsert_project_field(
            db,
            project_id=project_id,
            key=f"latest_artifact:{info.artifact}",
            value=entry,
            status="file_verified",
            source="execution",
        )
    return recorded


def update_memory_after_run(
    db: Session,
    *,
    project_id: str,
    task_id: str,
    skill: str,
    inputs: dict[str, str],
    raw_inputs: dict[str, str],
    params: dict[str, Any],
    summary: dict[str, Any] | None,
    artifacts: dict[str, dict[str, Any]],
) -> None:
    """Record facts from a confirmed run so follow-up tasks can inherit them."""
    upsert_project_field(
        db, project_id=project_id, key="last_task_id", value=task_id,
        status="file_verified", source="execution",
    )
    upsert_project_field(
        db, project_id=project_id, key="last_skill", value=skill,
        status="file_verified", source="execution",
    )
    if summary is not None:
        upsert_project_field(
            db, project_id=project_id, key="last_summary", value=summary,
            status="file_verified", source="execution",
        )
        upsert_project_field(
            db, project_id=project_id, key=f"summary:{skill}", value=summary,
            status="file_verified", source="execution",
        )
    if artifacts:
        upsert_project_field(
            db, project_id=project_id, key="last_artifacts", value=artifacts,
            status="file_verified", source="execution",
        )
    for key, raw in raw_inputs.items():
        # Prefer storing the logical artifact reference if the input came from
        # an upstream artifact so it stays resolvable after workspace moves.
        if isinstance(raw, str) and raw.startswith(("artifact:", "latest:")):
            stored = raw
        else:
            stored = inputs.get(key, raw)
        upsert_project_field(
            db, project_id=project_id, key=f"input:{key}", value=stored,
            status="user_confirmed", source="execution",
        )
    for key, value in params.items():
        upsert_project_field(
            db, project_id=project_id, key=f"param:{key}", value=value,
            status="user_confirmed", source="execution",
        )
    # Effective params per skill (includes defaults) for user-facing summary.
    upsert_project_field(
        db, project_id=project_id, key=f"params:{skill}", value=params,
        status="user_confirmed", source="execution",
    )


def memory_snapshot(db: Session, project_id: str) -> dict[str, Any]:
    """Compact structured memory for prompts and API responses."""
    items = list_project_context(db, project_id)
    data: dict[str, Any] = {}
    for item in items:
        if item.field_key in ("pending_task_id", "pending_skill", "token_usage"):
            continue
        data[item.field_key] = (item.value_json or {}).get("value")
    return data


def pending_proposal(db: Session, project_id: str) -> dict[str, Any] | None:
    task_id = get_project_value(db, project_id, "pending_task_id")
    skill = get_project_value(db, project_id, "pending_skill")
    if not task_id or not skill:
        return None
    task = db.get(Task, task_id)
    if task is None or task.project_id != project_id:
        return None
    if task.state not in ("interview", "awaiting_execution_approval", "understanding"):
        return None
    return {
        "task_id": task_id,
        "skill": skill,
        "state": task.state,
        "workflow": skill == "__workflow__",
    }


def clear_pending_proposal(db: Session, project_id: str) -> None:
    delete_project_field(db, project_id, "pending_task_id")
    delete_project_field(db, project_id, "pending_skill")


def file_digest(path: str) -> str:
    return sha256_file(path)
