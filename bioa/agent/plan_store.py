"""Approved AnalysisPlan snapshots, hashing and tamper/drift protection.

A proposal is converted into a canonical snapshot containing the skill
version, resolved input paths + SHA-256 hashes, effective parameters, design
metadata, dataset id and decomposed plan steps.  The snapshot is persisted in
the ``analysis_plans`` table with a content hash and referenced by the typed
conversation pending action.  Confirmation verifies the current context still
matches the approved snapshot (blocking post-approval drift) before writing an
``approval_records`` row and executing exactly the approved inputs/parameters.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from bioa.agent.memory import get_project_value, upsert_project_field
from bioa.db.models import AnalysisPlan, ApprovalRecord, Task
from bioa.execution.workspace import sha256_file
from bioa.skills.contract import SkillContract, SkillContractError, validate_params

PLAN_SNAPSHOT_VERSION = "bioa.analysis_plan_snapshot/v1"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def content_hash(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def _input_records(inputs: dict[str, Any]) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for key in sorted(inputs):
        raw = inputs[key]
        path = Path(str(raw))
        rec: dict[str, Any] = {"path": str(path.resolve()) if path.exists() else str(raw)}
        if path.is_file():
            try:
                rec["sha256"] = sha256_file(path)
                rec["size_bytes"] = path.stat().st_size
            except OSError:
                rec["sha256"] = None
        elif path.is_dir():
            rec["sha256"] = None
        records[key] = rec
    return records


def effective_params(
    contract: SkillContract,
    proposal: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    if proposal:
        raw.update(proposal.get("defaults") or {})
        raw.update(proposal.get("params") or {})
    if params:
        raw.update(params)
    try:
        resolved = validate_params(contract, raw)
    except SkillContractError:
        resolved = dict(raw)
    return {k: v for k, v in resolved.items() if v is not None}


def decompose_steps(
    contract: SkillContract,
    eff_params: dict[str, Any],
    *,
    requested_directions: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Decompose multi-contrast / up-down requests into explicit plan steps."""
    steps: list[dict[str, Any]] = []
    contrasts = eff_params.get("contrasts")
    contrast_list: list[str] = []
    if isinstance(contrasts, (list, tuple)):
        contrast_list = [str(c) for c in contrasts if str(c).strip()]
    elif isinstance(contrasts, str) and contrasts.strip():
        contrast_list = [contrasts.strip()]
    if len(contrast_list) > 1 and "contrast" in contract.params:
        for idx, contrast in enumerate(contrast_list, start=1):
            step_params = dict(eff_params)
            step_params["contrast"] = contrast
            step_params["contrasts"] = [contrast]
            steps.append({
                "step_id": f"{contract.name}-contrast-{idx}",
                "skill": contract.name,
                "title": f"Contrast {contrast}",
                "depends_on": [],
                "inputs": {},
                "parameters": step_params,
                "metadata": {"contrast": contrast, "step_kind": "contrast"},
            })
        return steps
    directions = [d for d in (requested_directions or []) if d in ("up", "down")]
    if len(directions) > 1 and "direction" in contract.params:
        for idx, direction in enumerate(directions, start=1):
            step_params = dict(eff_params)
            step_params["direction"] = direction
            steps.append({
                "step_id": f"{contract.name}-{direction}-{idx}",
                "skill": contract.name,
                "title": f"{direction} genes",
                "depends_on": [],
                "inputs": {},
                "parameters": step_params,
                "metadata": {"direction": direction, "step_kind": "direction"},
            })
        return steps
    steps.append({
        "step_id": f"{contract.name}-1",
        "skill": contract.name,
        "title": contract.description or contract.name,
        "depends_on": [],
        "inputs": {},
        "parameters": eff_params,
        "metadata": {"step_kind": "single"},
    })
    return steps


def build_snapshot(
    *,
    project_id: str,
    task_id: str,
    contract: SkillContract,
    inputs: dict[str, Any],
    params: dict[str, Any],
    dataset_id: str | None = None,
    design: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    requested_directions: list[str] | None = None,
    plan_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    eff = effective_params(contract, params=params)
    input_records = _input_records(inputs)
    directions = [
        d for d in (requested_directions or []) if d in ("up", "down")
    ]
    steps = decompose_steps(
        contract, eff, requested_directions=directions
    )
    snapshot: dict[str, Any] = {
        "snapshot_version": PLAN_SNAPSHOT_VERSION,
        "plan_id": plan_id,
        "project_id": project_id,
        "task_id": task_id,
        "skill": contract.name,
        "skill_version": contract.version,
        "contract_sha256": (
            hashlib.sha256(contract.path.read_bytes()).hexdigest()
            if contract.path.is_file()
            else None
        ),
        "dataset_id": dataset_id,
        "inputs": input_records,
        "params": eff,
        "design": design or {},
        "warnings": list(warnings or []),
        "requested_directions": directions,
        "steps": steps,
        "created_at": _now(),
    }
    if extra:
        snapshot.update(extra)
    snapshot["plan_hash"] = compute_snapshot_hash(snapshot)
    return snapshot


def compute_snapshot_hash(snapshot: dict[str, Any]) -> str:
    """Recompute the canonical hash (excludes volatile timestamp/id/warnings)."""
    hash_payload = {
        k: v for k, v in snapshot.items()
        if k not in ("created_at", "plan_id", "warnings", "plan_hash")
    }
    return content_hash(hash_payload)


def snapshot_integrity_ok(
    snapshot: dict[str, Any] | None,
    *,
    recorded_hash: str | None = None,
    plan_row_hash: str | None = None,
) -> bool:
    if not isinstance(snapshot, dict):
        return False
    embedded = snapshot.get("plan_hash")
    computed = compute_snapshot_hash(snapshot)
    if not embedded or embedded != computed:
        return False
    if recorded_hash is not None and recorded_hash != embedded:
        return False
    if plan_row_hash is not None and plan_row_hash != embedded:
        return False
    return True


def snapshot_mismatch_fields(approved: dict[str, Any], current: dict[str, Any]) -> list[str]:
    diffs: list[str] = []
    if approved.get("skill") != current.get("skill"):
        diffs.append("skill")
    if approved.get("skill_version") != current.get("skill_version"):
        diffs.append("skill_version")
    if approved.get("dataset_id") != current.get("dataset_id"):
        diffs.append("dataset_id")
    a_inputs = approved.get("inputs") or {}
    c_inputs = current.get("inputs") or {}
    if set(a_inputs) != set(c_inputs):
        diffs.append("inputs")
    else:
        for key in sorted(a_inputs):
            if (a_inputs.get(key) or {}).get("sha256") != (c_inputs.get(key) or {}).get("sha256") or \
                    (a_inputs.get(key) or {}).get("path") != (c_inputs.get(key) or {}).get("path"):
                diffs.append(f"input:{key}")
    if canonical_json(approved.get("params")) != canonical_json(current.get("params")):
        diffs.append("params")
    if canonical_json(approved.get("design") or {}) != canonical_json(current.get("design") or {}):
        diffs.append("design")
    if canonical_json(approved.get("steps")) != canonical_json(current.get("steps")):
        diffs.append("steps")
    return diffs


def _next_plan_version(db: Session, task_id: str) -> int:
    rows = list(
        db.execute(
            select(AnalysisPlan).where(AnalysisPlan.task_id == task_id)
        ).scalars()
    )
    return max((int(r.version or 1) for r in rows), default=0) + 1


def persist_pending_plan(
    db: Session,
    *,
    project_id: str,
    task: Task,
    contract: SkillContract,
    proposal: dict[str, Any],
    requested_directions: list[str] | None = None,
    derived_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a draft AnalysisPlan row + snapshot for a pending proposal."""
    dataset_id = proposal.get("dataset_spec_id") or get_project_value(
        db, project_id, f"task_dataset_id:{task.id}"
    )
    dataset_id = dataset_id if isinstance(dataset_id, str) else None
    warnings = [str(w) for w in (proposal.get("warnings") or [])]
    design = proposal.get("design") if isinstance(proposal.get("design"), dict) else {}
    plan_id = f"plan-{uuid.uuid4().hex[:12]}"
    snapshot = build_snapshot(
        project_id=project_id,
        task_id=task.id,
        contract=contract,
        inputs=proposal.get("inputs") or {},
        params={**(proposal.get("defaults") or {}), **(proposal.get("params") or {})},
        dataset_id=dataset_id,
        design=design,
        warnings=warnings,
        requested_directions=requested_directions,
        plan_id=plan_id,
        extra={
            "derived_params": dict(derived_params or {}),
            "post_hoc_threshold": dict(proposal.get("post_hoc_threshold") or {}),
        },
    )
    version = _next_plan_version(db, task.id)
    eff = snapshot["params"]
    inference = str(eff.get("inference_type") or "confirmatory").lower()
    if inference not in ("confirmatory", "exploratory"):
        inference = "confirmatory"
    row = AnalysisPlan(
        id=plan_id,
        task_id=task.id,
        version=version,
        status="draft",
        objective=str(proposal.get("research_question") or task.title or contract.description or contract.name),
        input_refs_json=snapshot["inputs"],
        design_json=design,
        assumptions_json={"warnings": warnings},
        methods_json={
            "skill": contract.name,
            "skill_version": contract.version,
            "parameters": eff,
            "steps": snapshot["steps"],
        },
        selected_skills_json=[
            {"skill": contract.name, "version": contract.version,
             "formula": design.get("formula") if isinstance(design, dict) else None}
        ],
        qc_json=proposal.get("pre_analysis_qc") or {},
        expected_outputs_json={
            o.artifact: {"kind": o.kind, "path": o.path}
            for o in contract.outputs
        },
        limitations_json=warnings,
        validation_criteria_json={"snapshot_version": PLAN_SNAPSHOT_VERSION},
        inference_type=inference,
        plan_hash=snapshot["plan_hash"],
    )
    db.add(row)
    db.flush()
    record = {"plan_id": plan_id, "plan_hash": snapshot["plan_hash"], "snapshot": snapshot}
    upsert_project_field(
        db,
        project_id=project_id,
        key=f"pending_plan_record:{task.id}",
        value=record,
        status="user_confirmed",
        source="analysis_plan",
    )
    return record


def persist_workflow_plan_row(
    db: Session,
    *,
    project_id: str,
    task: Task,
    plan_payload: dict[str, Any],
    plan_hash: str,
    research_question: str = "",
    requested_directions: list[str] | None = None,
) -> dict[str, Any]:
    """Persist a draft AnalysisPlan row for a pending workflow plan."""
    plan_id = f"plan-{uuid.uuid4().hex[:12]}"
    steps = []
    for idx, step in enumerate(plan_payload.get("steps") or [], start=1):
        if not isinstance(step, dict):
            continue
        steps.append({
            "step_id": str(step.get("step_id") or f"step-{idx}"),
            "skill": str(step.get("skill") or ""),
            "title": str(step.get("title") or ""),
            "depends_on": list(step.get("depends_on") or []),
            "inputs": dict(step.get("inputs") or {}),
            "parameters": dict(step.get("parameters") or {}),
        })
    row = AnalysisPlan(
        id=plan_id,
        task_id=task.id,
        version=_next_plan_version(db, task.id),
        status="draft",
        objective=research_question or task.title or "workflow",
        input_refs_json={
            s["step_id"]: s["inputs"] for s in steps if s.get("inputs")
        },
        design_json={},
        assumptions_json={},
        methods_json={
            "template": plan_payload.get("template") or "bulk_rnaseq",
            "workflow_id": plan_payload.get("workflow_id"),
            "steps": steps,
        },
        selected_skills_json=[
            {"skill": s["skill"], "step_id": s["step_id"]} for s in steps
        ],
        qc_json={},
        expected_outputs_json={},
        limitations_json=[],
        validation_criteria_json={
            "snapshot_version": PLAN_SNAPSHOT_VERSION,
            "workflow": True,
        },
        inference_type="confirmatory",
        plan_hash=plan_hash,
    )
    db.add(row)
    db.flush()
    return {"plan_id": plan_id, "plan_hash": plan_hash}


def load_pending_plan_record(
    db: Session, project_id: str, task_id: str
) -> dict[str, Any] | None:
    record = get_project_value(db, project_id, f"pending_plan_record:{task_id}")
    return record if isinstance(record, dict) else None


def verify_snapshot_against_context(
    *,
    approved_snapshot: dict[str, Any],
    contract: SkillContract,
    project_id: str,
    task_id: str,
    current_inputs: dict[str, Any],
    current_params: dict[str, Any],
    dataset_id: str | None = None,
) -> tuple[bool, list[str], dict[str, Any]]:
    current = build_snapshot(
        project_id=project_id,
        task_id=task_id,
        contract=contract,
        inputs=current_inputs,
        params=current_params,
        dataset_id=dataset_id if dataset_id is not None else approved_snapshot.get("dataset_id"),
        design=approved_snapshot.get("design") or {},
        requested_directions=approved_snapshot.get("requested_directions") or None,
    )
    # Re-use the step list from the approved snapshot when the inputs/params
    # match, so decomposition metadata is stable across confirm.
    diffs = snapshot_mismatch_fields(approved_snapshot, current)
    return (not diffs), diffs, current


def approve_plan(
    db: Session,
    *,
    plan_id: str | None,
    task: Task,
    snapshot: dict[str, Any] | None = None,
    approved_by: str = "user",
    approval_type: str = "plan",
    comment: str | None = None,
) -> ApprovalRecord:
    """Mark a plan current (superseding older ones) and write an ApprovalRecord."""
    plan_row: AnalysisPlan | None = None
    if plan_id:
        plan_row = db.get(AnalysisPlan, plan_id)
    if plan_row is not None:
        siblings = list(
            db.execute(
                select(AnalysisPlan).where(AnalysisPlan.task_id == task.id)
            ).scalars()
        )
        for sib in siblings:
            if sib.id != plan_row.id and sib.status == "current":
                sib.status = "superseded"
        plan_row.status = "current"
    input_hashes = {}
    if isinstance(snapshot, dict):
        input_hashes = {
            key: rec.get("sha256")
            for key, rec in (snapshot.get("inputs") or {}).items()
            if isinstance(rec, dict)
        }
    approval = ApprovalRecord(
        task_id=task.id,
        plan_id=plan_row.id if plan_row is not None else plan_id,
        approval_type=approval_type,
        plan_version=plan_row.version if plan_row is not None else 1,
        input_hashes_json=input_hashes,
        approved_by=approved_by,
        decision="approved",
        comment=comment
        or (
            f"plan_hash={snapshot.get('plan_hash')}"
            if isinstance(snapshot, dict)
            else None
        ),
    )
    db.add(approval)
    db.flush()
    return approval


def invalidate_plan(db: Session, plan_id: str | None, reason: str = "") -> None:
    if not plan_id:
        return
    row = db.get(AnalysisPlan, plan_id)
    if row is not None:
        row.status = "invalidated"
        if reason:
            limitations = list(row.limitations_json or [])
            limitations.append(reason)
            row.limitations_json = limitations
    db.flush()


def clear_pending_plan_record(db: Session, project_id: str, task_id: str) -> None:
    from bioa.agent.memory import delete_project_field

    delete_project_field(db, project_id, f"pending_plan_record:{task_id}")


def record_plan_results(
    db: Session,
    *,
    project_id: str,
    task_id: str,
    result_id: str | None,
    contrast_result_ids: list[str] | None = None,
    steps: list[dict[str, Any]] | None = None,
    status: str = "SUCCESS",
) -> dict[str, Any]:
    """Attach executed result IDs (incl. per-contrast steps) to the active plan."""
    contrast_ids = list(contrast_result_ids or [])
    step_results: list[dict[str, Any]] = []
    if isinstance(steps, list) and steps:
        for idx, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            entry = {
                "step_id": step.get("step_id"),
                "skill": step.get("skill"),
                "status": status,
            }
            meta = step.get("metadata") if isinstance(step.get("metadata"), dict) else {}
            if meta.get("contrast") and idx < len(contrast_ids):
                entry["contrast"] = meta.get("contrast")
                entry["result_id"] = contrast_ids[idx]
            elif meta.get("direction") and idx < len(contrast_ids):
                entry["direction"] = meta.get("direction")
                entry["result_id"] = contrast_ids[idx]
            elif result_id:
                entry["result_id"] = result_id
            step_results.append(entry)
    elif result_id or contrast_ids:
        step_results.append({
            "step_id": "1",
            "result_id": result_id or (contrast_ids[0] if contrast_ids else None),
            "result_ids": contrast_ids,
            "status": status,
        })
    row = None
    rows = list(
        db.execute(
            select(AnalysisPlan)
            .where(AnalysisPlan.task_id == task_id)
            .order_by(AnalysisPlan.version)
        ).scalars()
    )
    for candidate in reversed(rows):
        if candidate.status in ("current", "draft"):
            row = candidate
            break
    summary = {
        "task_id": task_id,
        "plan_id": row.id if row is not None else None,
        "plan_hash": row.plan_hash if row is not None else None,
        "result_id": result_id,
        "contrast_result_ids": contrast_ids,
        "step_results": step_results,
        "status": status,
    }
    if row is not None:
        methods = dict(row.methods_json or {})
        methods["execution_result_ids"] = {
            "result_id": result_id,
            "contrast_result_ids": contrast_ids,
            "step_results": step_results,
        }
        row.methods_json = methods
        qc = dict(row.qc_json or {})
        qc["execution_status"] = status
        row.qc_json = qc
    upsert_project_field(
        db,
        project_id=project_id,
        key=f"plan_results:{task_id}",
        value=summary,
        status="file_verified",
        source="analysis_plan",
    )
    existing = get_project_value(db, project_id, "last_plan_results")
    combined = dict(existing) if isinstance(existing, dict) else {}
    combined[str(task_id)] = summary
    upsert_project_field(
        db,
        project_id=project_id,
        key="last_plan_results",
        value=combined,
        status="file_verified",
        source="analysis_plan",
    )
    return summary


def resolve_active_approval(
    db: Session, task_id: str
) -> dict[str, Any]:
    """Return the current plan + latest approval for a task (for execution rows)."""
    plan_id = None
    plan_hash = None
    rows = list(
        db.execute(
            select(AnalysisPlan)
            .where(AnalysisPlan.task_id == task_id)
            .order_by(AnalysisPlan.version)
        ).scalars()
    )
    for row in reversed(rows):
        if row.status == "current":
            plan_id = row.id
            plan_hash = row.plan_hash
            break
    if plan_id is None and rows:
        plan_id = rows[-1].id
        plan_hash = rows[-1].plan_hash
    approval_id = None
    approvals = list(
        db.execute(
            select(ApprovalRecord)
            .where(ApprovalRecord.task_id == task_id)
            .order_by(ApprovalRecord.created_at)
        ).scalars()
    )
    for appr in reversed(approvals):
        if plan_id is None or appr.plan_id == plan_id:
            approval_id = appr.id
            break
    return {"plan_id": plan_id, "plan_hash": plan_hash, "approval_id": approval_id}
