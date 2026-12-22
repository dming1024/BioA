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
import os
import platform
import shutil
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from bioa import __version__
from bioa.db.enums import INFERENCE_TYPES
from bioa.db.models import (
    Artifact,
    ProjectContext,
    ProjectMessage,
    ProvenanceRecord,
    ScientificContext,
    Task,
)
from bioa.execution.r_runtime import detect_r_version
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
    result_id: str | None = None
    analysis_result: Any = None
    input_qc: Any = None
    output_qc: Any = None
    dataset_id: str | None = None


def _dataset_id_from_hashes(input_hashes: dict[str, str]) -> str:
    import hashlib
    import json as _json

    payload = _json.dumps(input_hashes, sort_keys=True).encode("utf-8")
    return "ds-" + hashlib.sha256(payload).hexdigest()[:12]


def _write_dataset_spec(
    contract: SkillContract,
    *,
    inputs: dict[str, Path],
    params: dict[str, Any],
    dataset_id: str,
    run_workspace: TaskWorkspace,
) -> Path | None:
    """Persist a lightweight DatasetSpec record next to the run archive."""
    try:
        from bioa.data.dataset_spec import DatasetFile, DatasetSpec
        from bioa.execution.preflight import resolve_profile

        spec = DatasetSpec(dataset_id=dataset_id)
        for key, path in inputs.items():
            input_spec = contract.inputs.get(key)
            profile = resolve_profile(input_spec) if input_spec else None
            spec.files.append(DatasetFile.from_path(path, role=profile or key))
        data_type = None
        for f in spec.files:
            if f.role:
                data_type = f.role
                break
        if data_type:
            spec.set_inferred("data_type", data_type, source="contract", confidence=1.0)
        expr_type = params.get("expression_type")
        if expr_type:
            spec.set_user_provided("expression_scale", str(expr_type), evidence="explicit skill parameter")
        target = run_workspace.root / "dataset_spec.json"
        spec.save(target)
        return target
    except Exception:
        return None


def _run_scientific_qc(
    contract: SkillContract,
    *,
    inputs: dict[str, Path],
    params: dict[str, Any],
    result: Any,
    summary: dict | None,
    project_workspace: ProjectWorkspace,
) -> tuple[Any, Any]:
    """Run pre/post analysis QC defensively (never breaks execution)."""
    from bioa.execution.preflight import resolve_profile
    from bioa.validation.input_qc import run_input_qc
    from bioa.validation.output_qc import run_output_qc

    target_profiles = {}
    for key, spec in contract.inputs.items():
        prof = resolve_profile(spec)
        if prof:
            target_profiles[key] = prof
    try:
        input_qc = run_input_qc(
            inputs,
            target_profiles=target_profiles,
            params=params,
            expression_scale=str(params.get("expression_type") or "") or None,
        )
    except Exception:
        input_qc = None
    try:
        artifact_paths = {}
        for art in result.artifacts:
            path = project_workspace.root / art.path
            artifact_paths[art.artifact] = path
        expected = {
            o.artifact: o.path for o in contract.outputs
            if getattr(o, "required", True)
        }
        output_qc = run_output_qc(
            artifact_paths,
            skill=contract.name,
            params=params,
            summary=summary,
            expected_artifacts=expected,
        )
    except Exception:
        output_qc = None
    return input_qc, output_qc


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


def _write_run_manifest(
    *,
    contract: SkillContract,
    task: Task,
    result: RunResult,
    run_id: str,
    inputs: dict[str, Path],
    project_workspace: ProjectWorkspace,
    run_workspace: TaskWorkspace,
    environment: dict[str, Any] | None = None,
) -> Path:
    """Write a reproducible run manifest (inputs, versions, params, artifacts)."""
    try:
        seed = int(os.environ.get("BIOA_RANDOM_SEED", "1"))
    except ValueError:
        seed = 1
    env_info = {
        k: v for k, v in (environment or {}).items()
        if k not in ("env", "extra_env")
    } if isinstance(environment, dict) else {}
    rscript_used = (environment or {}).get("rscript") if isinstance(environment, dict) else None
    manifest: dict[str, Any] = {
        "manifest_version": "bioa.run_manifest/v1",
        "run_id": run_id,
        "skill": contract.name,
        "skill_version": contract.version,
        "skill_path": str(contract.path),
        "task_id": task.id,
        "project_id": task.project_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "bioa_version": __version__,
        "runtime": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "r": detect_r_version(rscript_used),
        },
        "environment": env_info,
        "random_seed": seed,
        "params": result.params,
        "inputs": {
            key: {
                "workspace_path": rel,
                "original_path": str(inputs.get(key, "")),
                "sha256": result.input_hashes.get(key),
            }
            for key, rel in result.inputs.items()
        },
        "input_hashes": result.input_hashes,
        "artifacts": [
            {
                "artifact": artifact.artifact,
                "kind": artifact.kind,
                "path": artifact.path,
                "sha256": artifact.sha256,
                "size_bytes": artifact.size_bytes,
            }
            for artifact in result.artifacts
        ],
        "exit_code": result.exit_code,
        "ok": result.ok,
        "duration_s": round(result.duration_s, 4),
        "workspace": str(project_workspace.root),
        "run_workspace": str(run_workspace.root),
    }
    run_manifest_path = run_workspace.root / "run_manifest.json"
    run_manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    project_manifest = (
        project_workspace.outputs / contract.name / f"run_manifest_{run_id}.json"
    )
    project_manifest.parent.mkdir(parents=True, exist_ok=True)
    project_manifest.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return project_manifest


def _copy_visual_metadata(
    contract: SkillContract,
    *,
    run_workspace: TaskWorkspace,
    project_workspace: ProjectWorkspace,
    promoted: list[ArtifactInfo] | None = None,
) -> Path | None:
    """Promote the figure-skill ``metadata.json`` companion file.

    It is not a declared artifact (so artifact lists stay strictly contract
    driven), but it is written next to the skill's outputs for the batch/QAs
    workflow and human inspection.  Figure file names are remapped to the
    promoted (possibly run-versioned) artifact file names so the metadata
    always points at the latest rendered image.
    """
    source = run_workspace.outputs / "metadata.json"
    if not source.is_file():
        return None
    target = project_workspace.outputs / contract.name / "metadata.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] | None = None
    try:
        loaded = json.loads(source.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, json.JSONDecodeError):
        data = None
    if data is None:
        shutil.copyfile(source, target)
        return target
    if promoted:
        by_orig: dict[str, str] = {}
        for out in contract.outputs:
            if out.kind != "figure":
                continue
            orig_name = Path(out.path).name
            match = next(
                (a for a in promoted if a.artifact == out.artifact), None
            )
            if match is not None:
                by_orig[orig_name] = Path(match.path).name
        for fig in data.get("figures") or []:
            if isinstance(fig, dict) and fig.get("file") in by_orig:
                fig["file"] = by_orig[fig["file"]]
    target.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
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
    environment: dict[str, Any] | None = None,
    upstream_result_ids: list[str] | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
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
        env_rscript = (
            environment.get("rscript") if isinstance(environment, dict) else None
        )
        env_extra = (
            environment.get("env") or environment.get("extra_env")
            if isinstance(environment, dict)
            else None
        )
        result = run_skill(
            contract,
            inputs=inputs,
            params=params,
            workspace=run_workspace,
            rscript=env_rscript,
            extra_env=env_extra if isinstance(env_extra, dict) else None,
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
    _copy_visual_metadata(
        contract,
        run_workspace=run_workspace,
        project_workspace=project_workspace,
        promoted=promoted,
    )
    result = replace(result, artifacts=promoted)

    dataset_id = _dataset_id_from_hashes(result.input_hashes)
    _write_dataset_spec(
        contract,
        inputs=inputs,
        params=params,
        dataset_id=dataset_id,
        run_workspace=run_workspace,
    )
    input_qc, output_qc = _run_scientific_qc(
        contract,
        inputs=inputs,
        params=result.params,
        result=result,
        summary=summary,
        project_workspace=project_workspace,
    )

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

    manifest_path = _write_run_manifest(
        contract=contract,
        task=task,
        result=result,
        run_id=run_id,
        inputs=inputs,
        project_workspace=project_workspace,
        run_workspace=run_workspace,
        environment=environment,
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
        "manifest_path": str(manifest_path),
        "environment": (
            {k: v for k, v in environment.items() if k not in ("env", "extra_env")}
            if isinstance(environment, dict) else None
        ),
    }
    if confirmed_by is not None:
        payload["confirmed_by"] = confirmed_by
    if trigger_message_id is not None:
        payload["trigger_message_id"] = trigger_message_id

    # --- Phase 4: unified AnalysisResult + provenance + artifact store -----
    analysis_result = None
    try:
        from bioa.results.artifact_store import ArtifactStore
        from bioa.results.models import AnalysisResult, ArtifactRecord, new_result_id
        from bioa.results.provenance import build_provenance
        from bioa.skills.base import contract_hash

        result_id = new_result_id()
        artifact_records: list[ArtifactRecord] = []
        output_schema = {o.artifact: o.schema for o in contract.outputs}
        for artifact in result.artifacts:
            abs_path = (project_workspace.root / artifact.path).resolve()
            artifact_records.append(
                ArtifactRecord.from_file(
                    artifact.artifact,
                    abs_path,
                    kind=artifact.kind,
                    parent_result_id=result_id,
                    schema=output_schema.get(artifact.artifact) or {},
                    metadata={"skill": contract.name, "run_id": run_id},
                    checksum=artifact.sha256,
                )
            )
        r_version = None
        env_rscript = environment.get("rscript") if isinstance(environment, dict) else None
        try:
            r_version = detect_r_version(env_rscript)
        except Exception:
            r_version = None
        try:
            seed = int(os.environ.get("BIOA_RANDOM_SEED", "1"))
        except ValueError:
            seed = 1
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        provenance = build_provenance(
            skill_name=contract.name,
            skill_version=contract.version,
            contract_path=str(contract.path),
            contract_sha256=contract_hash(contract),
            params=result.params,
            input_hashes=result.input_hashes,
            input_paths={k: str(inputs.get(k, "")) for k in result.inputs},
            output_hashes={a.artifact: a.sha256 for a in result.artifacts},
            output_paths={a.artifact: str((project_workspace.root / a.path).resolve()) for a in result.artifacts},
            r_version=r_version,
            environment=environment,
            llm_provider=llm_provider,
            llm_model=llm_model,
            adaptation_records=list(getattr(task, "_bioa_adaptation_records", []) or []),
            upstream_result_ids=upstream_result_ids,
            dataset_id=dataset_id,
            random_seed=seed,
            started_at=manifest_data.get("created_at"),
            extra={
                "run_id": run_id,
                "task_id": task.id,
                "project_id": task.project_id,
                "manifest_path": str(manifest_path),
                "run_workspace": str(run_workspace.root),
                "workspace": str(project_workspace.root),
                "exit_code": result.exit_code,
            },
        )
        status = "SUCCESS" if result.ok else "FAILED"
        if result.ok and output_qc is not None and not output_qc.ok:
            status = "INVALID_RESULT"
        validation: dict[str, Any] = {}
        if input_qc is not None:
            validation["input_qc"] = input_qc.to_dict()
        if output_qc is not None:
            validation["output_qc"] = output_qc.to_dict()
        declared_outputs = {o.artifact: o.path for o in contract.outputs}
        analysis_result = AnalysisResult(
            result_id=result_id,
            project_id=task.project_id,
            task_id=task.id,
            skill_name=contract.name,
            skill_version=contract.version,
            status=status,
            dataset_id=dataset_id,
            parameters=result.params,
            summary=summary or {},
            outputs=declared_outputs,
            artifacts=artifact_records,
            validation=validation,
            provenance=provenance,
            run_id=run_id,
            upstream_result_ids=list(upstream_result_ids or []),
        )
        store = ArtifactStore(Path(data_dir) / "workspaces" / task.project_id)
        store.save_result(analysis_result)
        payload["result_id"] = result_id
        payload["dataset_id"] = dataset_id
    except Exception as exc:  # never fail execution because of result bookkeeping
        analysis_result = None
        payload["result_id_error"] = str(exc)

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
        result_id=analysis_result.result_id if analysis_result else None,
        analysis_result=analysis_result,
        input_qc=input_qc,
        output_qc=output_qc,
        dataset_id=dataset_id,
    )
