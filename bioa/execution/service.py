"""Shared execution service: run a skill and persist artifacts + provenance.

Used by both the explicit ``/execute`` endpoint and the conversational chat
endpoint (confirm-then-execute). The service **flushes** but never commits; the
caller owns the transaction so chat can record messages/state atomically.

Results are stored per *analysis project*: every run's declared outputs are
promoted into ``<workspaces>/<project_id>/outputs/<skill>/`` while the raw
per-run technical files stay archived under
``<workspaces>/<project_id>/_runs/<run_id>/``.
"""

from __future__ import annotations

import json
import shutil
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from bioa.db.enums import INFERENCE_TYPES
from bioa.db.models import (
    Artifact,
    ProjectContext,
    ProjectMessage,
    ProvenanceRecord,
    ScientificContext,
    Task,
)
from bioa.execution.runner import RunResult, run_skill
from bioa.execution.workspace import (
    ProjectWorkspace,
    TaskWorkspace,
    promote_artifact,
)
from bioa.skills.contract import ArtifactInfo, SkillContract


@dataclass
class ExecutionOutcome:
    run_id: str
    result: RunResult
    summary: dict | None
    inference_type: str | None
    workspace: Path
    run_workspace: Path


def read_summary(contract: SkillContract, workspace: Path) -> dict | None:
    for output in contract.outputs:
        if output.kind == "report" and output.path.endswith(".json"):
            path = Path(workspace) / output.path
            if path.is_file():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    return None
                return data if isinstance(data, dict) else None
    return None


def _promote_artifacts(
    contract: SkillContract,
    *,
    run_workspace: TaskWorkspace,
    project_workspace: ProjectWorkspace,
    artifacts: list[ArtifactInfo],
    run_id: str,
) -> list[ArtifactInfo]:
    promoted: list[ArtifactInfo] = []
    for artifact in artifacts:
        source = (run_workspace.root / artifact.path).resolve()
        if run_workspace.root.resolve() not in source.parents:
            raise ValueError(f"artifact escapes run workspace: {artifact.path!r}")
        rel_path, _ = promote_artifact(
            source=source,
            project_outputs=project_workspace.outputs,
            skill=contract.name,
            rel_output_path=artifact.path,
            sha256=artifact.sha256,
            run_id=run_id,
            return_root=project_workspace.root,
        )
        promoted.append(replace(artifact, path=rel_path))
    return promoted


def _copy_latest_log(
    contract: SkillContract,
    *,
    run_workspace: TaskWorkspace,
    project_workspace: ProjectWorkspace,
) -> Path | None:
    source = run_workspace.logs / "run.log"
    if not source.is_file():
        return None
    target = project_workspace.logs / f"{contract.name}.log"
    shutil.copyfile(source, target)
    return target


def migrate_project_outputs(
    db: Session,
    project_id: str,
    data_dir: str | Path,
    output_root: str | Path | None,
) -> int:
    """Copy legacy installation-workspace outputs into the project folder.

    Updates ``Artifact.path`` records plus project/task context and message
    payloads that reference the old output prefix.  Safe to call repeatedly;
    already-migrated artifacts are skipped.  Returns the number of artifacts
    whose DB path was updated.
    """
    if output_root is None:
        return 0
    new_root = Path(output_root).resolve()
    old_project_root = (Path(data_dir) / "workspaces" / project_id).resolve()
    old_outputs = old_project_root / "outputs"
    if old_outputs == new_root:
        return 0
    artifacts = list(
        db.execute(
            select(Artifact)
            .join(Task, Task.id == Artifact.task_id)
            .where(Task.project_id == project_id)
        ).scalars()
    )
    moved: dict[str, str] = {}
    for artifact in artifacts:
        old_path = Path(artifact.path)
        try:
            if not old_path.is_file():
                continue
            old_resolved = old_path.resolve()
        except OSError:
            continue
        try:
            old_resolved.relative_to(new_root)
            continue  # already under the new project results root
        except ValueError:
            pass
        try:
            rel = old_resolved.relative_to(old_outputs)
        except ValueError:
            meta = artifact.meta_json if isinstance(artifact.meta_json, dict) else {}
            skill = str(meta.get("skill") or "migrated")
            rel = Path(skill) / old_resolved.name
        dest = (new_root / rel).resolve()
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                from bioa.execution.workspace import sha256_file

                if sha256_file(dest) != sha256_file(old_resolved):
                    suffix = dest.suffix
                    stem = dest.name[: -len(suffix)] if suffix else dest.name
                    candidate = dest.with_name(f"{stem}_legacy{suffix}")
                    if not candidate.exists():
                        shutil.copyfile(old_resolved, candidate)
                    dest = candidate.resolve()
            else:
                shutil.copyfile(old_resolved, dest)
        except OSError:
            continue
        artifact.path = str(dest)
        if isinstance(artifact.meta_json, dict):
            meta = dict(artifact.meta_json)
            meta["migrated_from"] = str(old_resolved)
            artifact.meta_json = meta
        moved[str(old_resolved)] = str(dest)

    if not moved:
        return 0
    old_prefix = str(old_outputs)
    new_prefix = str(new_root)

    def replace_text(text: str) -> str:
        for old_path, new_path in moved.items():
            if old_path in text:
                text = text.replace(old_path, new_path)
        if old_prefix in text:
            text = text.replace(old_prefix, new_prefix)
        return text

    def replace_obj(obj):
        if isinstance(obj, str):
            return replace_text(obj)
        if isinstance(obj, dict):
            return {key: replace_obj(value) for key, value in obj.items()}
        if isinstance(obj, list):
            return [replace_obj(value) for value in obj]
        return obj

    # Project-level durable memory (latest_artifact / last_artifacts / input:...)
    for row in db.execute(
        select(ProjectContext).where(ProjectContext.project_id == project_id)
    ).scalars():
        if row.value_json is not None:
            row.value_json = replace_obj(row.value_json)
        if row.evidence_text:
            row.evidence_text = replace_text(row.evidence_text)
    # Task-level contexts
    task_ids = [
        tid
        for (tid,) in db.execute(
            select(Task.id).where(Task.project_id == project_id)
        ).all()
    ]
    if task_ids:
        for row in db.execute(
            select(ScientificContext).where(ScientificContext.task_id.in_(task_ids))
        ).scalars():
            if row.value_json is not None:
                row.value_json = replace_obj(row.value_json)
            if row.evidence_text:
                row.evidence_text = replace_text(row.evidence_text)
    # Conversation payloads / content shown in TUI and returned to scripts
    for msg in db.execute(
        select(ProjectMessage).where(ProjectMessage.project_id == project_id)
    ).scalars():
        if msg.content:
            msg.content = replace_text(msg.content)
        if msg.payload_json is not None:
            msg.payload_json = replace_obj(msg.payload_json)
    db.flush()
    return len(moved)


def execute_and_record(
    db: Session,
    task: Task,
    contract: SkillContract,
    inputs: dict[str, Path],
    params: dict[str, Any],
    data_dir: str | Path,
    *,
    confirmed_by: str | None = None,
    trigger_message_id: str | None = None,
    project_output_root: str | Path | None = None,
) -> ExecutionOutcome:
    run_id = uuid.uuid4().hex[:12]
    workspaces_root = Path(data_dir) / "workspaces"
    project_workspace = ProjectWorkspace.create(
        workspaces_root,
        task.project_id,
        output_root=project_output_root,
    )
    run_workspace = TaskWorkspace.create(
        workspaces_root,
        task.project_id,
        task.id,
        run_id=run_id,
    )

    timeout = float(contract.timeout_hint) if contract.timeout_hint else 600.0
    try:
        result = run_skill(
            contract,
            inputs=inputs,
            params=params,
            workspace=run_workspace,
            timeout=timeout,
        )
    finally:
        _copy_latest_log(
            contract,
            run_workspace=run_workspace,
            project_workspace=project_workspace,
        )

    summary = read_summary(contract, run_workspace.root)
    inference_type = summary.get("inference_type") if summary else None
    if inference_type not in INFERENCE_TYPES:
        inference_type = None

    promoted = _promote_artifacts(
        contract,
        run_workspace=run_workspace,
        project_workspace=project_workspace,
        artifacts=result.artifacts,
        run_id=run_id,
    )
    result = replace(result, artifacts=promoted)

    for artifact in result.artifacts:
        abs_path = (project_workspace.root / artifact.path).resolve()
        db.add(
            Artifact(
                task_id=task.id,
                kind=artifact.kind,
                path=str(abs_path),
                sha256=artifact.sha256,
                size_bytes=artifact.size_bytes,
                inference_type=inference_type,
                meta_json={
                    "artifact": artifact.artifact,
                    "skill": contract.name,
                    "run_id": run_id,
                    "run_workspace": str(run_workspace.root),
                },
            )
        )

    payload: dict[str, Any] = {
        "skill": contract.name,
        "version": contract.version,
        "run_id": run_id,
        "params": result.params,
        "inputs": result.inputs,
        "input_hashes": result.input_hashes,
        "exit_code": result.exit_code,
        "ok": result.ok,
        "workspace": str(project_workspace.root),
        "run_workspace": str(run_workspace.root),
    }
    if confirmed_by is not None:
        payload["confirmed_by"] = confirmed_by
    if trigger_message_id is not None:
        payload["trigger_message_id"] = trigger_message_id
    db.add(
        ProvenanceRecord(
            task_id=task.id, record_type="skill_run", payload_json=payload
        )
    )
    db.flush()

    return ExecutionOutcome(
        run_id=run_id,
        result=result,
        summary=summary,
        inference_type=inference_type,
        workspace=project_workspace.root,
        run_workspace=run_workspace.root,
    )
