"""Typed, persisted ConversationState and AnalysisRequest (Phase 5 Step 4).

The conversational engine historically kept pending-task pointers as flat
``project_contexts`` keys plus free-form message payloads.  This module makes
the conversation state typed and versioned while remaining backward compatible
with those keys:

* ``ConversationState`` — active project/task/skill/dataset, pending action
  (proposal / workflow / dataset interview), latest AnalysisRequest, confirmed
  fields, last result IDs/artifacts and turn counter;
* ``AnalysisRequest`` — typed record of the user's request (text, explicit
  skill, attachments, requested skills/contrasts/scale/method, dataset_id,
  message id, turn, confirmed fields) persisted with the state;
* ``load_conversation_state`` / ``save_conversation_state`` — SQLite-backed
  persistence in ``project_contexts["conversation_state"]`` with legacy
  reconstruction for existing databases and strict project isolation.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from bioa.agent.memory import (
    get_project_value,
    list_project_context,
    list_project_messages,
    upsert_project_field,
)
from bioa.db.models import ProjectMessage, Task

STATE_VERSION = "bioa.conversation_state/v1"
_STATE_KEY = "conversation_state"
_WORKFLOW_MARKER = "__workflow__"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class AnalysisRequest(BaseModel):
    """Typed representation of one user analysis/chat request."""

    request_id: str = Field(default_factory=lambda: f"req-{uuid.uuid4().hex[:12]}")
    project_id: str = ""
    task_id: str | None = None
    message_id: str | None = None
    turn_index: int = 0
    action: str = "message"
    text: str = ""
    explicit_skill: str | None = None
    attachments: dict[str, str] = Field(default_factory=dict)
    requested_skill: str | None = None
    requested_skills: list[str] = Field(default_factory=list)
    requested_contrasts: list[str] = Field(default_factory=list)
    requested_scale: str | None = None
    requested_method: str | None = None
    requested_directions: list[str] = Field(default_factory=list)
    confirmed_fields: dict[str, Any] = Field(default_factory=dict)
    dataset_id: str | None = None
    created_at: str = Field(default_factory=_now)


class PendingAction(BaseModel):
    """Reference to a pending proposal / workflow / dataset interview."""

    kind: str = "proposal"  # proposal | workflow | dataset_interview | interview
    task_id: str | None = None
    skill: str | None = None
    state: str | None = None
    workflow: bool = False
    proposal_snapshot: dict[str, Any] | None = None
    plan_id: str | None = None
    plan_hash: str | None = None
    workflow_plan: dict[str, Any] | None = None
    workflow_plan_hash: str | None = None
    dataset_interview: dict[str, Any] | None = None
    missing_fields: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=_now)


class ConversationState(BaseModel):
    state_version: str = STATE_VERSION
    project_id: str = ""
    active_task_id: str | None = None
    active_skill: str | None = None
    active_dataset_id: str | None = None
    active_request: AnalysisRequest | None = None
    pending: PendingAction | None = None
    turn_count: int = 0
    confirmed_fields: dict[str, Any] = Field(default_factory=dict)
    last_result_ids: dict[str, str] = Field(default_factory=dict)
    last_contrast_result_ids: dict[str, list[str]] = Field(default_factory=dict)
    last_plan_results: dict[str, Any] = Field(default_factory=dict)
    last_artifacts: dict[str, Any] = Field(default_factory=dict)
    last_workflow: dict[str, Any] | None = None
    warnings: list[str] = Field(default_factory=list)
    updated_at: str = Field(default_factory=_now)

    # Backward-compatible flat views used by older call sites/tests.
    @property
    def pending_task_id(self) -> str | None:
        return self.pending.task_id if self.pending else None

    @property
    def pending_skill(self) -> str | None:
        return self.pending.skill if self.pending else None

    def clear_pending(self) -> None:
        self.pending = None


_CONTRAST_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9_.+/-])([A-Za-z][A-Za-z0-9_.+/-]*)\s*(?:_vs_|vs\.?|versus)\s*([A-Za-z][A-Za-z0-9_.+/-]*)",
    re.IGNORECASE,
)
_CONTRAST_CN_RE = re.compile(
    r"(?:比较|对比)\s*(.+?)\s*(?:和|与|跟)\s*(.+?)(?=\s*(?:做|进行|用|跑|重新|再跑|生成|计算|执行|分析|的|，|。|；|;|$))"
)
_SCALE_TOKENS = ("tpm", "fpkm", "logcpm", "log2cpm", "counts")
_METHOD_TOKENS = ("deseq2", "edger", "limma")


def parse_request_metadata(text: str | None) -> dict[str, Any]:
    """Deterministically extract contrasts/scale/method/directions from text."""
    raw = text or ""
    lowered = raw.lower()
    contrasts: list[str] = []
    for m in _CONTRAST_LATIN_RE.finditer(raw):
        value = f"{m.group(1)}_vs_{m.group(2).rstrip('.')}"
        if value.lower() not in {c.lower() for c in contrasts}:
            contrasts.append(value)
    if not contrasts:
        for m in _CONTRAST_CN_RE.finditer(raw):
            value = f"{m.group(1).strip()}_vs_{m.group(2).strip()}"
            if value.lower() not in {c.lower() for c in contrasts}:
                contrasts.append(value)
    scale = None
    for token in _SCALE_TOKENS:
        if re.search(rf"(?<![a-z0-9]){token}(?![a-z0-9])", lowered):
            scale = "logcpm" if token in ("logcpm", "log2cpm") else token
            break
    method = None
    for token in _METHOD_TOKENS:
        if re.search(rf"(?<![a-z0-9]){token}(?![a-z0-9])", lowered):
            method = token
            break
    directions: list[str] = []
    has_up = bool(re.search(r"上调|up[- ]?regulat|(?<![a-z0-9])up(?![a-z0-9])", lowered))
    has_down = bool(re.search(r"下调|down[- ]?regulat|(?<![a-z0-9])down(?![a-z0-9])", lowered))
    if has_up and has_down:
        directions = ["up", "down"]
    elif has_up:
        directions = ["up"]
    elif has_down:
        directions = ["down"]
    return {
        "requested_contrasts": contrasts,
        "requested_scale": scale,
        "requested_method": method,
        "requested_directions": directions,
    }


def build_analysis_request(
    *,
    project_id: str,
    text: str | None,
    action: str = "message",
    attachments: dict[str, str] | None = None,
    explicit_skill: str | None = None,
    task_id: str | None = None,
    message_id: str | None = None,
    turn_index: int = 0,
    dataset_id: str | None = None,
    confirmed_fields: dict[str, Any] | None = None,
) -> AnalysisRequest:
    meta = parse_request_metadata(text)
    return AnalysisRequest(
        project_id=project_id,
        task_id=task_id,
        message_id=message_id,
        turn_index=turn_index,
        action=action,
        text=(text or "").strip(),
        explicit_skill=explicit_skill,
        attachments=dict(attachments or {}),
        requested_skill=explicit_skill,
        requested_skills=[explicit_skill] if explicit_skill else [],
        requested_contrasts=meta["requested_contrasts"],
        requested_scale=meta["requested_scale"],
        requested_method=meta["requested_method"],
        requested_directions=meta["requested_directions"],
        confirmed_fields=dict(confirmed_fields or {}),
        dataset_id=dataset_id,
    )


def _latest_proposal_payload(db: Session, project_id: str, task_id: str) -> dict | None:
    rows = list(
        db.execute(
            select(ProjectMessage)
            .where(
                ProjectMessage.project_id == project_id,
                ProjectMessage.task_id == task_id,
                ProjectMessage.message_type == "approval_request",
            )
            .order_by(ProjectMessage.created_at)
        ).scalars()
    )
    for msg in reversed(rows):
        payload = msg.payload_json if isinstance(msg.payload_json, dict) else {}
        proposal = payload.get("proposal")
        if isinstance(proposal, dict):
            return proposal
    return None


def _legacy_pending(
    db: Session, project_id: str, task_state: str | None = None
) -> PendingAction | None:
    task_id = get_project_value(db, project_id, "pending_task_id")
    skill = get_project_value(db, project_id, "pending_skill")
    if not task_id or not skill:
        return None
    task = db.get(Task, task_id)
    if task is None or task.project_id != project_id:
        return None
    if task.state not in ("interview", "awaiting_execution_approval", "understanding"):
        return None
    workflow = skill == _WORKFLOW_MARKER or task.analysis_type == "__workflow__"
    plan_record = get_project_value(db, project_id, f"pending_plan_record:{task_id}")
    proposal = None
    plan_id = None
    plan_hash = None
    if isinstance(plan_record, dict):
        proposal = plan_record.get("snapshot")
        plan_id = plan_record.get("plan_id")
        plan_hash = plan_record.get("plan_hash")
    elif not workflow:
        proposal = _latest_proposal_payload(db, project_id, task_id)
    workflow_plan = None
    workflow_plan_hash = None
    if workflow:
        raw_plan = get_project_value(db, project_id, f"pending_workflow_plan:{task_id}")
        if isinstance(raw_plan, dict):
            workflow_plan = raw_plan
        workflow_plan_hash = get_project_value(
            db, project_id, f"pending_workflow_plan_hash:{task_id}"
        )
        if not plan_hash:
            plan_hash = workflow_plan_hash
    data_interview = get_project_value(db, project_id, f"data_interview:{task_id}")
    if not isinstance(data_interview, dict):
        data_interview = None
    kind = "workflow" if workflow else (
        "dataset_interview" if data_interview is not None else "proposal"
    )
    return PendingAction(
        kind=kind,
        task_id=task_id,
        skill=skill,
        state=task.state,
        workflow=workflow,
        proposal_snapshot=proposal if isinstance(proposal, dict) else None,
        plan_id=plan_id if isinstance(plan_id, str) else None,
        plan_hash=plan_hash if isinstance(plan_hash, str) else None,
        workflow_plan=workflow_plan,
        workflow_plan_hash=(
            workflow_plan_hash if isinstance(workflow_plan_hash, str) else None
        ),
        dataset_interview=data_interview,
    )


def _legacy_state(db: Session, project_id: str) -> ConversationState:
    state = ConversationState(project_id=project_id)
    pending = _legacy_pending(db, project_id)
    state.pending = pending
    if pending is not None:
        state.active_task_id = pending.task_id
        state.active_skill = pending.skill
    last_workflow_task = get_project_value(db, project_id, "last_workflow_task_id")
    if isinstance(last_workflow_task, str):
        state.last_workflow = {
            "task_id": last_workflow_task,
            "workflow_id": get_project_value(db, project_id, "last_workflow_id"),
            "status": get_project_value(db, project_id, "last_workflow_status"),
        }
    for row in list_project_context(db, project_id):
        if row.field_key.startswith("latest_result_id:"):
            skill = row.field_key.split(":", 1)[1]
            value = (row.value_json or {}).get("value")
            if isinstance(value, str):
                state.last_result_ids[skill] = value
        elif row.field_key == "last_artifacts":
            value = (row.value_json or {}).get("value")
            if isinstance(value, dict):
                state.last_artifacts = value
    # Restore the most recent request from task-scoped request fields.
    request_rows = [
        row for row in list_project_context(db, project_id)
        if row.field_key.startswith("analysis_request:")
    ]
    if request_rows:
        raw = (request_rows[-1].value_json or {}).get("value")
        if isinstance(raw, dict):
            try:
                state.active_request = AnalysisRequest.model_validate(raw)
            except Exception:
                state.active_request = None
    if state.active_request is None:
        messages = [
            m for m in list_project_messages(db, project_id)
            if m.role == "user" and m.content and m.content not in ("(confirm)", "(cancel)")
        ]
        state.turn_count = len(
            [m for m in list_project_messages(db, project_id) if m.role == "user"]
        )
        if messages:
            last = messages[-1]
            state.active_request = build_analysis_request(
                project_id=project_id,
                text=last.content,
                task_id=last.task_id,
                message_id=last.id,
                turn_index=state.turn_count,
            )
    else:
        state.turn_count = len(
            [m for m in list_project_messages(db, project_id) if m.role == "user"]
        )
    return state


def load_conversation_state(db: Session, project_id: str) -> ConversationState:
    """Load persisted typed state, reconstructing it from legacy keys if absent."""
    raw = get_project_value(db, project_id, _STATE_KEY)
    if isinstance(raw, dict):
        try:
            state = ConversationState.model_validate(raw)
        except Exception:
            state = _legacy_state(db, project_id)
        else:
            if not state.project_id:
                state.project_id = project_id
            if state.project_id != project_id:
                # Never leak another project's conversation state.
                state = ConversationState(
                    project_id=project_id,
                    warnings=["conversation_state project mismatch ignored"],
                )
            else:
                # Validate pending task ownership; clear stale/cross-project refs.
                if state.pending is not None and state.pending.task_id:
                    task = db.get(Task, state.pending.task_id)
                    if task is None or task.project_id != project_id:
                        state.pending = None
                        state.warnings.append("pending task did not belong to project")
                elif state.pending is not None and state.pending.skill:
                    # A pending pointer without a task id is stale.
                    if not get_project_value(db, project_id, "pending_task_id"):
                        state.pending = None
            return state
    return _legacy_state(db, project_id)


def save_conversation_state(
    db: Session, project_id: str, state: ConversationState
) -> ConversationState:
    state.project_id = project_id
    state.state_version = STATE_VERSION
    state.updated_at = _now()
    upsert_project_field(
        db,
        project_id=project_id,
        key=_STATE_KEY,
        value=state.model_dump(mode="json"),
        status="user_confirmed",
        source="conversation_state",
    )
    return state


def refresh_state_from_db(
    db: Session,
    project_id: str,
    state: ConversationState,
    *,
    request: AnalysisRequest | None = None,
    task_id: str | None = None,
    skill: str | None = None,
    dataset_id: str | None = None,
    proposal: dict[str, Any] | None = None,
) -> ConversationState:
    """Synchronize legacy pending/result keys into the typed state and persist."""
    pending = _legacy_pending(db, project_id)
    if pending is not None:
        # Preserve the freshly created snapshot/proposal in the same turn.
        if proposal is not None and not pending.proposal_snapshot:
            pending.proposal_snapshot = proposal
        record = get_project_value(
            db, project_id, f"pending_plan_record:{pending.task_id}"
        )
        if isinstance(record, dict):
            pending.plan_id = record.get("plan_id") or pending.plan_id
            pending.plan_hash = record.get("plan_hash") or pending.plan_hash
        if pending.workflow and not pending.workflow_plan:
            raw_plan = get_project_value(
                db, project_id, f"pending_workflow_plan:{pending.task_id}"
            )
            if isinstance(raw_plan, dict):
                pending.workflow_plan = raw_plan
        existing = state.pending
        if (
            existing is not None
            and existing.task_id == pending.task_id
            and existing.proposal_snapshot
            and not pending.proposal_snapshot
        ):
            pending.proposal_snapshot = existing.proposal_snapshot
    state.pending = pending
    if task_id:
        state.active_task_id = task_id
    elif pending is not None:
        state.active_task_id = pending.task_id
    if skill:
        state.active_skill = None if skill == _WORKFLOW_MARKER else skill
    elif pending is not None and pending.skill:
        state.active_skill = pending.skill
    for row in list_project_context(db, project_id):
        if row.field_key.startswith("latest_result_id:"):
            sk = row.field_key.split(":", 1)[1]
            value = (row.value_json or {}).get("value")
            if isinstance(value, str):
                state.last_result_ids[sk] = value
        elif row.field_key.startswith("dataset_id:"):
            value = (row.value_json or {}).get("value")
            if isinstance(value, str) and not state.active_dataset_id:
                state.active_dataset_id = value
    last_artifacts = get_project_value(db, project_id, "last_artifacts")
    if isinstance(last_artifacts, dict):
        state.last_artifacts = last_artifacts
    last_wf_task = get_project_value(db, project_id, "last_workflow_task_id")
    if isinstance(last_wf_task, str):
        state.last_workflow = {
            "task_id": last_wf_task,
            "workflow_id": get_project_value(db, project_id, "last_workflow_id"),
            "status": get_project_value(db, project_id, "last_workflow_status"),
            "summary": get_project_value(db, project_id, "last_workflow_summary"),
            "result_ids": (
                (get_project_value(db, project_id, "last_workflow_summary") or {}).get("result_ids")
                if isinstance(get_project_value(db, project_id, "last_workflow_summary"), dict)
                else None
            ),
        }
    if request is not None:
        state.active_request = request
        if request.task_id:
            upsert_project_field(
                db,
                project_id=project_id,
                key=f"analysis_request:{request.task_id}",
                value=request.model_dump(mode="json"),
                status="user_confirmed",
                source="conversation_state",
            )
    if dataset_id:
        state.active_dataset_id = dataset_id
    if request is not None and request.confirmed_fields:
        state.confirmed_fields.update(request.confirmed_fields)
    plan_results = get_project_value(db, project_id, "last_plan_results")
    if isinstance(plan_results, dict):
        state.last_plan_results = plan_results
    save_conversation_state(db, project_id, state)
    return state
