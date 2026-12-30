"""Shared execution service: run a skill and persist artifacts + provenance.

Used by both the explicit ``/execute`` endpoint and the conversational chat
endpoint (confirm-then-execute). The service **flushes** but never commits; the
caller owns the transaction so chat can record messages/state atomically.

Results are stored per *analysis project*: every run's declared outputs are
promoted into the shared project results directory while the raw
per-run technical files stay archived under
``<workspaces>/<project_id>/_runs/<run_id>/``.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from bioa import __version__
from bioa.core.errors import diagnose_failure
from bioa.db.enums import INFERENCE_TYPES
from bioa.db.models import (
    AnalysisPlan,
    Artifact,
    Execution,
    ProjectContext,
    ProjectMessage,
    ProvenanceRecord,
    ScientificContext,
    Task,
)
from bioa.execution.r_runtime import detect_r_version
from bioa.execution.runner import ExecutionError, RunResult
from bioa.execution.workspace import (
    ProjectWorkspace,
    TaskWorkspace,
    promote_artifact,
)
from bioa.skills.contract import ArtifactInfo, SkillContract
from bioa.skills.base import SkillStatus
from bioa.skills.executor import SkillExecutor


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
    qc_errors: list[str] = field(default_factory=list)
    contrast_result_ids: list[str] = field(default_factory=list)
    skill_status: str = "SUCCESS"
    skill_result: Any = None
    lifecycle: list[dict[str, Any]] = field(default_factory=list)
    constraint_verdict: dict[str, Any] = field(default_factory=dict)
    failure_guidance: dict[str, Any] = field(default_factory=dict)
    manifest_path: str | None = None
    artifact_ids: list[str] = field(default_factory=list)
    execution_id: str | None = None
    plan_id: str | None = None
    approval_id: str | None = None
    plan_hash: str | None = None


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
    dataset_spec_path: str | None = None,
) -> Path | None:
    """Archive the canonical DatasetSpec next to the run archive.

    In the chat path the canonical DatasetSpec created by dataset_flow is
    copied verbatim (same dataset_id/content); direct service callers without
    a chat spec fall back to a lightweight record for compatibility.
    """
    try:
        target = run_workspace.root / "dataset_spec.json"
        if dataset_spec_path and Path(dataset_spec_path).is_file():
            import shutil as _shutil

            _shutil.copyfile(dataset_spec_path, target)
            return target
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
) -> tuple[Any, Any, list[str]]:
    """Run post-analysis QC; exceptions are recorded, never silently dropped."""
    from bioa.execution.preflight import resolve_profile
    from bioa.validation.input_qc import is_confirmatory_analysis, run_input_qc
    from bioa.validation.output_qc import run_output_qc

    qc_errors: list[str] = []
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
            skill_name=contract.name,
            confirmatory=is_confirmatory_analysis(contract.name, params),
        )
    except Exception as exc:
        input_qc = None
        qc_errors.append(f"input_qc: {type(exc).__name__}: {exc}")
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
    except Exception as exc:
        output_qc = None
        qc_errors.append(f"output_qc: {type(exc).__name__}: {exc}")
    return input_qc, output_qc, qc_errors


def _enforce_pre_execution_safety(
    contract: SkillContract,
    inputs: dict[str, Path],
    params: dict[str, Any],
) -> None:
    """Pre-execution scientific safety checks for direct service callers too."""
    from bioa.execution.preflight import (
        evaluate_pre_analysis_qc,
        semantics_issues_for_inputs,
    )
    from bioa.skills.contract import validate_params

    sem_issues = semantics_issues_for_inputs(contract, inputs)
    if sem_issues:
        raise ExecutionError(
            "执行前科学 QC 阻断：" + "; ".join(
                f"[{i.get('code')}] {i.get('message')}" for i in sem_issues
            )
        )
    resolved = validate_params(contract, params)
    expr = str(resolved.get("expression_type") or "").lower()
    method = str(resolved.get("method") or "auto").lower()
    inference = str(resolved.get("inference_type") or "").lower()
    if expr and expr != "counts" and method in ("deseq2", "edger") and inference != "exploratory":
        raise ExecutionError(
            f"执行前科学 QC 阻断：输入表达尺度为 {expr}（非 counts），但选择了需要原始 counts 的方法 {method}。"
            "请改用 limma，或显式确认 exploratory 覆盖。"
        )
    qc = evaluate_pre_analysis_qc(
        contract, inputs, resolved, expression_scale=expr or None
    )
    if qc is not None and not qc.ok:
        details = "; ".join(f"[{i.code}] {i.message}" for i in qc.blockers)
        raise ExecutionError(f"执行前科学 QC 阻断：{details}")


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
    extra: dict[str, Any] | None = None,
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
    if extra:
        for key, value in extra.items():
            if value is not None:
                manifest[key] = value
        # Bind canonical artifact identity (same IDs as DB rows / AnalysisResult)
        # onto the manifest artifact list.
        records = extra.get("artifact_records") or []
        if isinstance(records, list):
            lookup = {
                (rec.get("artifact"), rec.get("path")): rec
                for rec in records
                if isinstance(rec, dict)
            }
            for item in manifest.get("artifacts", []):
                rec = lookup.get((item.get("artifact"), item.get("path")))
                if rec:
                    item["artifact_id"] = rec.get("artifact_id")
                    item["promoted_path"] = rec.get("promoted_path")
    run_manifest_path = run_workspace.root / "run_manifest.json"
    run_manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    project_manifest = (
        project_workspace.outputs / f"run_manifest_{run_id}.json"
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
    outputs_root = project_workspace.outputs
    outputs_root.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] | None = None
    try:
        loaded = json.loads(source.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, json.JSONDecodeError):
        data = None
    if data is None:
        text = source.read_text(encoding="utf-8")
        target = outputs_root / "metadata.json"
        target.write_text(text, encoding="utf-8")
        # Keep a per-skill copy so a later figure skill does not overwrite the
        # visualization metadata of an earlier one in the shared folder.
        try:
            (outputs_root / f"metadata_{contract.name}.json").write_text(
                text, encoding="utf-8"
            )
        except OSError:
            pass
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
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    target = outputs_root / "metadata.json"
    target.write_text(payload, encoding="utf-8")
    try:
        (outputs_root / f"metadata_{contract.name}.json").write_text(
            payload, encoding="utf-8"
        )
    except OSError:
        pass
    return target


def _copy_matrix_semantics_sidecar(
    contract: SkillContract,
    *,
    run_workspace: TaskWorkspace,
    project_workspace: ProjectWorkspace,
    promoted: list[ArtifactInfo],
    summary: dict | None,
) -> Path | None:
    """Promote authoritative matrix-semantics sidecar next to promoted matrix."""
    semantics = summary.get("matrix_semantics") if isinstance(summary, dict) else None
    if not semantics and contract.name != "batch_correction":
        return None
    source = None
    for cand in (
        run_workspace.outputs / "corrected_expression.metadata.json",
        run_workspace.outputs / "corrected_expression.csv.metadata.json",
    ):
        if cand.is_file():
            source = cand
            break
    target_artifact = None
    for art in promoted:
        if art.artifact == "corrected_matrix" or art.path.lower().endswith(("corrected_expression.csv",)):
            target_artifact = art
            break
    if target_artifact is None and promoted:
        target_artifact = promoted[0]
    if target_artifact is None:
        return None
    promoted_path = (project_workspace.root / target_artifact.path).resolve()
    sidecar = promoted_path.with_name(promoted_path.stem + ".metadata.json")
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    if source is not None:
        shutil.copyfile(source, sidecar)
    else:
        sidecar.write_text(
            json.dumps(
                {
                    "semantics_version": "bioa.matrix_semantics/v1",
                    "matrix_semantics": semantics or "log_expression_batch_adjusted",
                    "count_based_de_allowed": False,
                    "allowed_uses": ["exploratory_analysis", "visualization"],
                    "semantics_source": "artifact_metadata",
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    return sidecar


def migrate_project_outputs(
    db: Session,
    project_id: str,
    data_dir: str | Path,
    output_root: str | Path | None,
) -> int:
    """Flatten/migrate legacy per-skill outputs into the shared results folder.

    Updates ``Artifact.path`` records plus project/task context and message
    payloads that reference old output paths.  Safe to call repeatedly;
    already-migrated artifacts are skipped.  Returns the number of artifacts
    whose DB path was updated.
    """
    if output_root is None:
        return 0
    new_root = Path(output_root).resolve()
    old_project_root = (Path(data_dir) / "workspaces" / project_id).resolve()
    old_outputs = old_project_root / "outputs"
    artifacts = list(
        db.execute(
            select(Artifact)
            .join(Task, Task.id == Artifact.task_id)
            .where(Task.project_id == project_id)
        ).scalars()
    )
    moved: dict[str, str] = {}
    from bioa.execution.workspace import sha256_file

    def _copy_flattened(old_resolved: Path, rel: Path) -> Path | None:
        dest = (new_root / rel).resolve()
        if dest == old_resolved:
            return None
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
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
            return None
        return dest

    for artifact in artifacts:
        old_path = Path(artifact.path)
        try:
            if not old_path.is_file():
                continue
            old_resolved = old_path.resolve()
        except OSError:
            continue
        meta = artifact.meta_json if isinstance(artifact.meta_json, dict) else {}
        skill = str(meta.get("skill") or "").strip()

        # 1) Artifact already lives under the project results root but in a
        #    legacy per-skill subfolder -> flatten into the shared folder.
        try:
            rel_existing = old_resolved.relative_to(new_root)
        except ValueError:
            rel_existing = None
        if rel_existing is not None:
            if not skill or len(rel_existing.parts) < 2 or rel_existing.parts[0] != skill:
                continue
            flattened = Path(*rel_existing.parts[1:])
            if rel_existing == flattened:
                continue
            dest = _copy_flattened(old_resolved, flattened)
            if dest is None:
                continue
            artifact.path = str(dest)
            meta2 = dict(meta)
            meta2["migrated_from"] = str(old_resolved)
            artifact.meta_json = meta2
            moved[str(old_resolved)] = str(dest)
            continue

        # 2) Artifact lives in the legacy installation workspace -> copy into
        #    the flat project results folder.
        try:
            rel = old_resolved.relative_to(old_outputs)
        except ValueError:
            rel = Path(old_resolved.name)
        if skill and len(rel.parts) > 1 and rel.parts[0] == skill:
            rel = Path(*rel.parts[1:])
        dest = _copy_flattened(old_resolved, rel)
        if dest is None:
            continue
        artifact.path = str(dest)
        meta2 = dict(meta)
        meta2["migrated_from"] = str(old_resolved)
        artifact.meta_json = meta2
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
    dataset_id: str | None = None,
    dataset_spec_path: str | None = None,
    plan_id: str | None = None,
    approval_id: str | None = None,
    attempt_no: int = 1,
    plan_hash: str | None = None,
    provenance_extra: dict[str, Any] | None = None,
    commit_before_execute: bool = False,
) -> ExecutionOutcome:
    _enforce_pre_execution_safety(contract, inputs, params)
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
    execution_id: str | None = None
    execution_row: Execution | None = None
    resolved_plan_hash = plan_hash
    if plan_id and approval_id:
        plan_row = db.get(AnalysisPlan, plan_id)
        if plan_row is not None and not resolved_plan_hash:
            resolved_plan_hash = plan_row.plan_hash
        execution_row = Execution(
            task_id=task.id,
            plan_id=plan_id,
            approval_id=approval_id,
            attempt_no=int(attempt_no or 1),
            status="running",
            params_json=dict(params or {}),
            started_at=datetime.now(timezone.utc),
        )
        db.add(execution_row)
        db.flush()
        execution_id = execution_row.id
        if commit_before_execute:
            # Release the SQLite write transaction before the potentially
            # long R process so the UI can keep reading/writing in parallel.
            db.commit()

    timeout = float(contract.timeout_hint) if contract.timeout_hint else 600.0
    env_extra = (
        environment.get("env") if isinstance(environment, dict) else None
    ) or (
        environment.get("extra_env") if isinstance(environment, dict) else None
    )
    try:
        # Unified execution path: every chat/workflow/direct run goes through
        # SkillExecutor (lifecycle, declared preconditions/scientific
        # constraints, matrix semantics and design-based preflight).
        skill_result = SkillExecutor().run(
            contract,
            inputs=inputs,
            params=params,
            workspace=run_workspace,
            rscript=environment.get("rscript") if isinstance(environment, dict) else None,
            extra_env=env_extra if isinstance(env_extra, dict) else None,
            timeout=timeout,
            environment=environment,
            dataset_id=dataset_id,
            upstream_result_ids=upstream_result_ids,
            llm_provider=llm_provider,
            llm_model=llm_model,
        )
    except Exception:
        if execution_row is not None:
            execution_row.status = "failed"
            execution_row.ended_at = datetime.now(timezone.utc)
            db.flush()
        raise
    finally:
        _copy_latest_log(
            contract,
            run_workspace=run_workspace,
            project_workspace=project_workspace,
        )

    skill_status = (
        skill_result.status.value
        if isinstance(skill_result.status, Enum)
        else str(skill_result.status)
    )
    lifecycle = list(skill_result.lifecycle or [])
    if not lifecycle:
        lifecycle = list(
            ((skill_result.provenance or {}).get("lifecycle") or [])
        )
    lifecycle_stages = [str(t.get("stage")) for t in lifecycle if isinstance(t, dict)]
    constraint_verdict = dict(skill_result.constraint_verdict or {})
    if not constraint_verdict:
        constraint_verdict = dict(
            ((skill_result.provenance or {}).get("constraint_verdict") or {})
        )
    if "RUNNING" not in lifecycle_stages:
        detail = "; ".join(str(e) for e in (skill_result.errors or [])) or "preflight failed"
        raise ExecutionError(f"执行前校验/约束阻断：{detail}")
    if skill_result.exit_code is None:
        detail = "; ".join(str(e) for e in (skill_result.errors or [])) or "skill execution failed"
        raise ExecutionError(detail)
    artifact_infos = [
        ArtifactInfo(
            artifact=str(a.get("artifact")),
            kind=str(a.get("kind") or "other"),
            path=str(a.get("path")),
            size_bytes=int(a.get("size_bytes") or 0),
            sha256=str(a.get("sha256") or ""),
        )
        for a in (skill_result.artifacts or [])
        if isinstance(a, dict) and a.get("artifact")
    ]
    resolved_params = dict(skill_result.params or {})
    if not resolved_params:
        from bioa.skills.contract import validate_params

        resolved_params = validate_params(contract, params)
    result = RunResult(
        skill=contract.name,
        exit_code=int(skill_result.exit_code or 0),
        stdout=skill_result.stdout or "",
        stderr=skill_result.stderr or "",
        params=resolved_params,
        inputs=dict(skill_result.resolved_inputs or {}),
        input_hashes=dict(skill_result.input_hashes or {}),
        artifacts=artifact_infos,
        workspace=run_workspace.root,
        script_path=Path(skill_result.script_path or (run_workspace.scripts / "run.R")),
        duration_s=float(skill_result.duration_s or 0.0),
    )
    if (
        skill_result.exit_code == 0
        and skill_status == SkillStatus.INVALID_RESULT.value
        and not artifact_infos
    ):
        # Post-run declared-output validation failed without producing
        # artifacts: surface as an observable execution failure.
        detail = "; ".join(str(e) for e in (skill_result.errors or [])) or "invalid result"
        raise ExecutionError(f"技能输出校验失败：{detail}")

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
    _copy_matrix_semantics_sidecar(
        contract,
        run_workspace=run_workspace,
        project_workspace=project_workspace,
        promoted=promoted,
        summary=summary,
    )
    matrix_semantics = (
        summary.get("matrix_semantics") if isinstance(summary, dict) else None
    )
    result = replace(result, artifacts=promoted)

    dataset_id = dataset_id or _dataset_id_from_hashes(result.input_hashes)
    _write_dataset_spec(
        contract,
        inputs=inputs,
        params=params,
        dataset_id=dataset_id,
        run_workspace=run_workspace,
        dataset_spec_path=dataset_spec_path,
    )
    input_qc, output_qc, qc_errors = _run_scientific_qc(
        contract,
        inputs=inputs,
        params=result.params,
        result=result,
        summary=summary,
        project_workspace=project_workspace,
    )

    # --- Unified status from SkillResult + post-run QC ---------------------
    if skill_status not in ("SUCCESS", "PARTIAL_SUCCESS", "FAILED", "INVALID_RESULT"):
        skill_status = "SUCCESS" if result.ok else "FAILED"
    if not result.ok and skill_status in ("SUCCESS", "PARTIAL_SUCCESS"):
        skill_status = "FAILED"
    qc_failed = bool(
        qc_errors
        or (output_qc is not None and not output_qc.ok)
        or (input_qc is not None and not input_qc.ok)
    )
    status = skill_status
    if status in ("SUCCESS", "PARTIAL_SUCCESS") and qc_failed:
        status = "INVALID_RESULT"
    if execution_row is not None:
        execution_row.status = (
            "succeeded" if status in ("SUCCESS", "PARTIAL_SUCCESS") else "failed"
        )
        execution_row.exit_code = result.exit_code
        execution_row.input_hashes_json = dict(result.input_hashes or {})
        execution_row.params_json = dict(result.params or {})
        execution_row.ended_at = datetime.now(timezone.utc)
        db.flush()

    # Determine result IDs up-front so DB Artifact rows, run manifest,
    # AnalysisResult and provenance all share the same canonical identity.
    contrast_manifest: dict[str, Any] | None = None
    _cm_path = run_workspace.outputs / "contrasts" / "multi_contrast_manifest.json"
    if _cm_path.is_file():
        try:
            _cm_data = json.loads(_cm_path.read_text(encoding="utf-8"))
            if isinstance(_cm_data, dict) and isinstance(_cm_data.get("contrasts"), list):
                contrast_manifest = _cm_data
        except (OSError, json.JSONDecodeError):
            contrast_manifest = None
    contrast_entries = [
        e for e in ((contrast_manifest or {}).get("contrasts") or [])
        if isinstance(e, dict)
    ]
    primary_result_id: str | None = None
    contrast_rids: list[str] = []
    try:
        from bioa.results.models import new_result_id

        if contrast_entries:
            contrast_rids = [new_result_id() for _ in contrast_entries]
            primary_result_id = contrast_rids[0]
        else:
            primary_result_id = new_result_id()
    except Exception:
        primary_result_id = None

    # Canonical artifact identity shared by DB rows, manifest, AnalysisResult.
    canonical_artifact_ids: dict[tuple[str, str], str] = {}
    for artifact in result.artifacts:
        abs_path = (project_workspace.root / artifact.path).resolve()
        key = (artifact.artifact, str(abs_path))
        canonical_artifact_ids.setdefault(
            key, f"art-{uuid.uuid4().hex[:12]}"
        )

    first_result_id = primary_result_id
    artifact_briefs = []
    for artifact in result.artifacts:
        abs_path = (project_workspace.root / artifact.path).resolve()
        aid = canonical_artifact_ids[(artifact.artifact, str(abs_path))]
        artifact_briefs.append({
            "artifact_id": aid,
            "artifact": artifact.artifact,
            "kind": artifact.kind,
            "path": artifact.path,
            "promoted_path": str(abs_path),
            "sha256": artifact.sha256,
            "size_bytes": artifact.size_bytes,
        })

    for artifact in result.artifacts:
        abs_path = (project_workspace.root / artifact.path).resolve()
        aid = canonical_artifact_ids[(artifact.artifact, str(abs_path))]
        db.add(
            Artifact(
                id=aid,
                task_id=task.id,
                kind=artifact.kind,
                path=str(abs_path),
                sha256=artifact.sha256,
                size_bytes=artifact.size_bytes,
                inference_type=inference_type,
                meta_json={
                    "artifact_id": aid,
                    "artifact": artifact.artifact,
                    "skill": contract.name,
                    "run_id": run_id,
                    "task_id": task.id,
                    "result_id": primary_result_id,
                    "result_ids": list(contrast_rids or ([primary_result_id] if primary_result_id else [])),
                    "dataset_id": dataset_id,
                    "run_workspace": str(run_workspace.root),
                    "lifecycle_stages": lifecycle_stages,
                    "execution_id": execution_id,
                    "plan_id": plan_id,
                    "approval_id": approval_id,
                    "plan_hash": resolved_plan_hash,
                    **(
                        {
                            "matrix_semantics": matrix_semantics,
                            "count_based_de_allowed": bool(
                                summary.get("count_based_de_allowed", False)
                            ) if isinstance(summary, dict) else False,
                            "allowed_uses": (
                                summary.get("allowed_uses")
                                if isinstance(summary, dict) else None
                            ),
                        }
                        if matrix_semantics
                        else {}
                    ),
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
        extra={
            **(
                {
                    key: value
                    for key, value in provenance_extra.items()
                    if value is not None
                }
                if isinstance(provenance_extra, dict)
                else {}
            ),
            "result_id": primary_result_id,
            "result_ids": list(contrast_rids or ([primary_result_id] if primary_result_id else [])),
            "artifact_ids": [a["artifact_id"] for a in artifact_briefs],
            "artifact_records": artifact_briefs,
            "dataset_id": dataset_id,
            "upstream_result_ids": list(upstream_result_ids or []),
            "skill_status": skill_status,
            "status": status,
            "lifecycle": lifecycle,
            "constraint_verdict": constraint_verdict,
            "execution_id": execution_id,
            "plan_id": plan_id,
            "approval_id": approval_id,
            "plan_hash": resolved_plan_hash,
            "qc_decision": {
                "status": status,
                "input_qc_ok": (input_qc.ok if input_qc is not None else None),
                "output_qc_ok": (output_qc.ok if output_qc is not None else None),
                "qc_errors": list(qc_errors),
            },
        },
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
        "skill_status": skill_status,
        "status": status,
        "lifecycle": lifecycle,
        "constraint_verdict": constraint_verdict,
        "dataset_id": dataset_id,
        "upstream_result_ids": list(upstream_result_ids or []),
        "result_id": primary_result_id,
        "result_ids": list(contrast_rids or ([primary_result_id] if primary_result_id else [])),
        "artifact_ids": [a["artifact_id"] for a in artifact_briefs],
        "execution_id": execution_id,
        "plan_id": plan_id,
        "approval_id": approval_id,
        "plan_hash": resolved_plan_hash,
    }
    if confirmed_by is not None:
        payload["confirmed_by"] = confirmed_by
    if trigger_message_id is not None:
        payload["trigger_message_id"] = trigger_message_id
    if qc_errors:
        payload["qc_errors"] = list(qc_errors)
    if matrix_semantics:
        payload["matrix_semantics"] = matrix_semantics
        payload["count_based_de_allowed"] = False
    if isinstance(provenance_extra, dict):
        for key, value in provenance_extra.items():
            if key not in payload:
                payload[key] = value

    # --- Unified AnalysisResult + provenance + artifact store --------------
    analysis_result = None
    contrast_result_ids: list[str] = []
    try:
        from bioa.results.artifact_store import ArtifactStore
        from bioa.results.models import AnalysisResult, ArtifactRecord, new_result_id
        from bioa.results.provenance import build_provenance
        from bioa.skills.base import contract_hash

        result_id = primary_result_id or new_result_id()
        primary_result_id = result_id
        output_schema = {o.artifact: o.schema for o in contract.outputs}
        primary_contrast_meta: dict[str, Any] = {}
        if isinstance(summary, dict):
            for _k in (
                "contrast", "numerator", "denominator", "reference_level",
                "model_reference_level", "log2fc_direction", "fdr_scope", "fdr_method",
            ):
                if summary.get(_k) is not None:
                    primary_contrast_meta[_k] = summary.get(_k)

        def _make_artifact_record(
            artifact: Any,
            *,
            parent_result_id: str,
            metadata: dict[str, Any],
        ) -> Any:
            abs_path = (project_workspace.root / artifact.path).resolve()
            aid = canonical_artifact_ids.get(
                (artifact.artifact, str(abs_path))
            ) or f"art-{uuid.uuid4().hex[:12]}"
            canonical_artifact_ids[(artifact.artifact, str(abs_path))] = aid
            rec = ArtifactRecord.from_file(
                artifact.artifact,
                abs_path,
                kind=artifact.kind,
                parent_result_id=parent_result_id,
                schema=output_schema.get(artifact.artifact) or {},
                metadata=metadata,
                checksum=artifact.sha256,
            )
            rec.artifact_id = aid
            return rec

        artifact_records: list[Any] = []
        for artifact in result.artifacts:
            artifact_records.append(
                _make_artifact_record(
                    artifact,
                    parent_result_id=result_id,
                    metadata={
                        "artifact_id": canonical_artifact_ids.get(
                            (artifact.artifact, str((project_workspace.root / artifact.path).resolve()))
                        ),
                        "skill": contract.name,
                        "run_id": run_id,
                        "result_id": result_id,
                        "dataset_id": dataset_id,
                        **(
                            {"contrast_metadata": primary_contrast_meta}
                            if primary_contrast_meta else {}
                        ),
                        **(
                            {"matrix_semantics": matrix_semantics,
                             "count_based_de_allowed": False}
                            if matrix_semantics else {}
                        ),
                    },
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
        common_extra: dict[str, Any] = {
            "run_id": run_id,
            "task_id": task.id,
            "project_id": task.project_id,
            "manifest_path": str(manifest_path),
            "run_workspace": str(run_workspace.root),
            "workspace": str(project_workspace.root),
            "exit_code": result.exit_code,
            "result_id": result_id,
            "artifact_ids": [a["artifact_id"] for a in artifact_briefs],
            "skill_status": skill_status,
            "status": status,
            "lifecycle": lifecycle,
            "constraint_verdict": constraint_verdict,
            "scientific_constraints": list(contract.scientific_constraints),
            "execution_id": execution_id,
            "plan_id": plan_id,
            "approval_id": approval_id,
            "plan_hash": resolved_plan_hash,
            "qc_decision": {
                "status": status,
                "input_qc_ok": (input_qc.ok if input_qc is not None else None),
                "output_qc_ok": (output_qc.ok if output_qc is not None else None),
                "qc_errors": list(qc_errors),
            },
            **(
                {"matrix_semantics": matrix_semantics,
                 "count_based_de_allowed": False,
                 "matrix_semantics_source": "artifact_metadata"}
                if matrix_semantics else {}
            ),
        }
        if isinstance(provenance_extra, dict):
            for key, value in provenance_extra.items():
                if key not in common_extra:
                    common_extra[key] = value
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
            extra=common_extra,
        )
        validation: dict[str, Any] = {
            "skill_status": skill_status,
            "status": status,
            "constraints": constraint_verdict,
            "lifecycle": lifecycle,
            "qc_decision": common_extra["qc_decision"],
        }
        if input_qc is not None:
            validation["input_qc"] = input_qc.to_dict()
        if output_qc is not None:
            validation["output_qc"] = output_qc.to_dict()
        if qc_errors:
            validation["qc_errors"] = list(qc_errors)
        declared_outputs = {o.artifact: o.path for o in contract.outputs}
        store = ArtifactStore(Path(data_dir) / "workspaces" / task.project_id)
        contrast_results: list[Any] = []
        if contrast_entries:
            for entry, c_rid in zip(contrast_entries, contrast_rids):
                cid = str(entry.get("contrast_id") or "")
                c_summary: dict[str, Any] = {}
                s_rel = entry.get("summary_json")
                if isinstance(s_rel, str):
                    s_path = run_workspace.root / s_rel
                    if s_path.is_file():
                        try:
                            loaded = json.loads(s_path.read_text(encoding="utf-8"))
                            if isinstance(loaded, dict):
                                c_summary = loaded
                        except (OSError, json.JSONDecodeError):
                            c_summary = {}
                c_infos = [
                    a for a in result.artifacts
                    if (cid and (f"contrasts/{cid}/" in str(a.path).replace("\\", "/")
                                 or f"contrasts/{cid}/" in str(a.artifact)))
                ]
                if not c_infos:
                    c_infos = list(result.artifacts)
                c_records: list[Any] = []
                for a in c_infos:
                    c_records.append(
                        _make_artifact_record(
                            a,
                            parent_result_id=c_rid,
                            metadata={
                                "skill": contract.name,
                                "run_id": run_id,
                                "result_id": c_rid,
                                "contrast": entry.get("contrast"),
                                "contrast_metadata": {
                                    k: entry.get(k)
                                    for k in (
                                        "contrast", "numerator", "denominator",
                                        "reference_level", "model_reference_level",
                                        "log2fc_direction", "fdr_scope", "fdr_method",
                                    )
                                },
                            },
                        )
                    )
                contrast_params = dict(result.params)
                for key in (
                    "contrast", "numerator", "denominator", "reference_level",
                    "model_reference_level", "log2fc_direction", "fdr_scope", "fdr_method",
                ):
                    if entry.get(key) is not None:
                        contrast_params[key] = entry[key]
                contrast_params["contrast_result_id"] = c_rid
                c_provenance = build_provenance(
                    skill_name=contract.name,
                    skill_version=contract.version,
                    contract_path=str(contract.path),
                    contract_sha256=contract_hash(contract),
                    params=contrast_params,
                    input_hashes=result.input_hashes,
                    input_paths={k: str(inputs.get(k, "")) for k in result.inputs},
                    output_hashes={a.artifact: a.sha256 for a in c_infos},
                    output_paths={a.artifact: str((project_workspace.root / a.path).resolve()) for a in c_infos},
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
                        **common_extra,
                        "result_id": c_rid,
                        "artifact_ids": [r.artifact_id for r in c_records],
                        "contrast_metadata": {
                            k: entry.get(k)
                            for k in (
                                "contrast", "numerator", "denominator", "reference_level",
                                "model_reference_level", "log2fc_direction", "fdr_scope", "fdr_method",
                            )
                        },
                    },
                )
                c_ar = AnalysisResult(
                    result_id=c_rid,
                    project_id=task.project_id,
                    task_id=task.id,
                    skill_name=contract.name,
                    skill_version=contract.version,
                    status=status,
                    dataset_id=dataset_id,
                    parameters=contrast_params,
                    summary=c_summary or {},
                    outputs=declared_outputs,
                    artifacts=c_records,
                    validation=validation,
                    provenance=c_provenance,
                    run_id=run_id,
                    upstream_result_ids=list(upstream_result_ids or []),
                )
                store.save_result(c_ar)
                contrast_results.append(c_ar)
                contrast_result_ids.append(c_rid)
            if contrast_results:
                analysis_result = contrast_results[0]
                result_id = analysis_result.result_id
                payload["result_id"] = result_id
                payload["contrast_result_ids"] = list(contrast_result_ids)
                payload["result_ids"] = list(contrast_result_ids)
                payload["dataset_id"] = dataset_id
        if not contrast_results:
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
            store.save_result(analysis_result)
            payload["result_id"] = result_id
            payload["dataset_id"] = dataset_id
        if contrast_result_ids:
            payload["contrast_result_ids"] = list(contrast_result_ids)
    except Exception as exc:  # observable bookkeeping failure (task fails via qc_errors)
        analysis_result = None
        payload["result_id_error"] = str(exc)
        qc_errors.append(f"result bookkeeping: {type(exc).__name__}: {exc}")
        status = "INVALID_RESULT"
        payload["status"] = status
        payload["qc_errors"] = list(qc_errors)
        if execution_row is not None:
            execution_row.status = "failed"
            execution_row.ended_at = datetime.now(timezone.utc)
            db.flush()

    prov_record = ProvenanceRecord(
        task_id=task.id,
        record_type="skill_run",
        payload_json=payload,
        execution_id=execution_id,
    )
    db.add(prov_record)
    db.flush()

    failure_guidance: dict[str, Any] = {}
    if status not in ("SUCCESS", "PARTIAL_SUCCESS"):
        raw_guidance = dict(getattr(skill_result, "failure_guidance", None) or {})
        if not raw_guidance:
            failure_errors = [
                *(getattr(skill_result, "errors", None) or []),
                *(qc_errors or []),
            ]
            raw_guidance = diagnose_failure(
                errors=failure_errors or result.stderr or result.stdout,
                stage=(
                    "output_validation"
                    if status == "INVALID_RESULT"
                    else "execution"
                ),
            ).to_dict()
        failure_guidance = raw_guidance
        payload["failure_guidance"] = failure_guidance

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
        qc_errors=list(qc_errors),
        contrast_result_ids=list(contrast_result_ids),
        skill_status=status,
        skill_result=skill_result,
        lifecycle=lifecycle,
        constraint_verdict=constraint_verdict,
        failure_guidance=failure_guidance,
        manifest_path=str(manifest_path),
        artifact_ids=[a["artifact_id"] for a in artifact_briefs],
        execution_id=execution_id,
        plan_id=plan_id,
        approval_id=approval_id,
        plan_hash=resolved_plan_hash,
    )
