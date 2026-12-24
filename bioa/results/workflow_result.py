"""Workflow-level AnalysisResult + QC + provenance persistence (Phase 5 Step 5).

Each workflow execution produces one authoritative workflow AnalysisResult in
the project ArtifactStore, linking every step result ID and artifact with
deterministic IDs/checksums, workflow status/QC decision, plan/approval IDs and
lifecycle provenance.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import AnalysisResult, ArtifactRecord, new_result_id
from bioa.results.provenance import build_provenance


def _workflow_status(plan_status: str) -> str:
    mapping = {
        "succeeded": "SUCCESS",
        "partial": "PARTIAL_SUCCESS",
        "failed": "FAILED",
        "cancelled": "FAILED",
    }
    return mapping.get(str(plan_status), "FAILED")


def persist_workflow_result(
    db: Any,
    *,
    data_dir: str | Path,
    project_id: str,
    task_id: str,
    workflow_id: str,
    skill_name: str,
    plan: Any,
    result_ids: list[str] | None = None,
    artifacts: list[dict[str, Any]] | None = None,
    step_records: list[dict[str, Any]] | None = None,
    plan_id: str | None = None,
    approval_id: str | None = None,
    plan_hash: str | None = None,
    dataset_id: str | None = None,
    upstream_result_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Persist a workflow-level AnalysisResult (and return its metadata)."""
    result_id = new_result_id()
    plan_status = str(getattr(plan, "status", "failed"))
    succeeded_steps = [
        s for s in getattr(plan, "steps", [])
        if getattr(s, "status", "") == "succeeded"
    ]
    failed_steps = [
        s for s in getattr(plan, "steps", [])
        if getattr(s, "status", "") == "failed"
    ]
    skipped_steps = [
        s for s in getattr(plan, "steps", [])
        if getattr(s, "status", "") == "skipped"
    ]
    cancelled_steps = [
        s for s in getattr(plan, "steps", [])
        if getattr(s, "status", "") == "cancelled"
    ]
    status = _workflow_status(plan_status)
    if plan_status == "cancelled" and succeeded_steps:
        status = "PARTIAL_SUCCESS"

    steps_summary = []
    for s in getattr(plan, "steps", []):
        steps_summary.append({
            "step_id": getattr(s, "step_id", ""),
            "skill": getattr(s, "skill", ""),
            "status": getattr(s, "status", ""),
            "result_ref": getattr(s, "result_ref", None),
            "error": getattr(s, "error", None),
            "result_summary": dict(getattr(s, "result_summary", {}) or {}),
        })
    qc = {
        "ok": status == "SUCCESS",
        "workflow_status": plan_status,
        "n_steps": len(steps_summary),
        "n_succeeded": len(succeeded_steps),
        "n_failed": len(failed_steps),
        "n_skipped": len(skipped_steps),
        "n_cancelled": len(cancelled_steps),
        "failed_steps": [getattr(s, "step_id", "") for s in failed_steps],
        "skipped_steps": [getattr(s, "step_id", "") for s in skipped_steps],
        "cancelled_steps": [getattr(s, "step_id", "") for s in cancelled_steps],
    }
    records: list[ArtifactRecord] = []
    output_hashes: dict[str, str] = {}
    output_paths: dict[str, str] = {}
    for item in artifacts or []:
        if not isinstance(item, dict):
            continue
        path = Path(str(item.get("path") or ""))
        if not path.is_file():
            continue
        name = str(item.get("artifact") or path.name)
        meta = {
            "workflow_id": workflow_id,
            "step_id": item.get("step_id"),
            "skill": item.get("skill"),
            "source_result_id": item.get("result_id"),
            "run_id": item.get("run_id"),
            "artifact_id": item.get("artifact_id"),
        }
        rec = ArtifactRecord.from_file(
            name,
            path,
            kind=str(item.get("kind") or "other"),
            parent_result_id=result_id,
            metadata=meta,
            checksum=str(item.get("sha256") or "") or None,
        )
        if item.get("artifact_id"):
            rec.artifact_id = str(item["artifact_id"])
        records.append(rec)
        output_hashes[name] = rec.checksum or ""
        output_paths[name] = str(path.resolve())
    summary = {
        "workflow_id": workflow_id,
        "status": plan_status,
        "steps": steps_summary,
        "result_ids": list(result_ids or []),
        "step_records": list(step_records or []),
        "n_artifacts": len(records),
        "plan_id": plan_id,
        "plan_hash": plan_hash,
    }
    provenance = build_provenance(
        skill_name=skill_name,
        skill_version="workflow",
        params={"workflow_id": workflow_id, "steps": steps_summary},
        input_hashes={},
        input_paths={},
        output_hashes=output_hashes,
        output_paths=output_paths,
        upstream_result_ids=list(result_ids or []) + list(upstream_result_ids or []),
        dataset_id=dataset_id,
        extra={
            "run_id": workflow_id,
            "task_id": task_id,
            "project_id": project_id,
            "workflow_id": workflow_id,
            "workflow_status": plan_status,
            "workflow_qc": qc,
            "plan_id": plan_id,
            "approval_id": approval_id,
            "plan_hash": plan_hash,
            "step_result_ids": list(result_ids or []),
            "result_ids": list(result_ids or []),
            "lifecycle": [
                {"stage": "DISCOVERED", "at": datetime.now(timezone.utc).isoformat()},
                {"stage": "RUNNING", "at": datetime.now(timezone.utc).isoformat()},
                {"stage": "COMPLETED" if status in ("SUCCESS", "PARTIAL_SUCCESS") else "FAILED",
                 "at": datetime.now(timezone.utc).isoformat()},
            ],
            "qc_decision": {"status": status, "workflow_qc": qc},
        },
    )
    wf_result = AnalysisResult(
        result_id=result_id,
        project_id=project_id,
        task_id=task_id,
        skill_name=skill_name,
        skill_version="workflow",
        status=status,
        dataset_id=dataset_id,
        parameters={"workflow_id": workflow_id, "plan_id": plan_id, "plan_hash": plan_hash},
        summary=summary,
        outputs={"steps": [s["step_id"] for s in steps_summary]},
        artifacts=records,
        validation={"workflow_qc": qc, "status": status, "qc_decision": {"status": status, "workflow_qc": qc}},
        provenance=provenance,
        run_id=workflow_id,
        upstream_result_ids=list(result_ids or []),
    )
    store = ArtifactStore(Path(data_dir) / "workspaces" / project_id)
    store.save_result(wf_result)
    return {
        "result_id": result_id,
        "status": status,
        "workflow_status": plan_status,
        "qc": qc,
        "artifact_ids": [r.artifact_id for r in records],
        "summary": summary,
        "provenance": provenance,
    }
