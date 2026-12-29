"""Scientific context reads/writes, required-field computation and proposal.

Statuses are the provenance three-state plus ``missing``:
``file_verified | user_confirmed | agent_inferred | missing``. A value or
status change writes a ``ContextRevision`` and bumps ``version``; an identical
re-write does not.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from bioa.db.models import ContextRevision, ScientificContext
from bioa.execution.paths import path_is_allowed
from bioa.skills.inline_inputs import alternative_groups
from bioa.skills.contract import (
    ParamSpec,
    SkillContract,
    SkillContractError,
    check_param_value,
    path_matches_input_spec,
    validate_params,
)

READY_INPUT_STATUSES = ("file_verified", "user_confirmed")
READY_PARAM_STATUS = "user_confirmed"


def list_context(db: Session, task_id: str) -> list[ScientificContext]:
    stmt = (
        select(ScientificContext)
        .where(ScientificContext.task_id == task_id)
        .order_by(ScientificContext.field_key)
    )
    return list(db.execute(stmt).scalars())


def get_context_map(db: Session, task_id: str) -> dict[str, ScientificContext]:
    return {row.field_key: row for row in list_context(db, task_id)}


def upsert_field(
    db: Session,
    *,
    task_id: str,
    key: str,
    value: Any,
    status: str,
    source: str | None,
    evidence: str | None,
    is_required: bool,
) -> ScientificContext:
    new_value_json = {"value": value}
    row = db.execute(
        select(ScientificContext).where(
            ScientificContext.task_id == task_id,
            ScientificContext.field_key == key,
        )
    ).scalar_one_or_none()

    if row is None:
        row = ScientificContext(
            task_id=task_id,
            field_key=key,
            value_json=new_value_json,
            status=status,
            source=source,
            evidence_text=evidence,
            is_required=is_required,
            version=1,
        )
        db.add(row)
        db.add(
            ContextRevision(
                task_id=task_id,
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
    row.is_required = is_required
    if value_changed or status_changed:
        row.version = (row.version or 1) + 1
        db.add(
            ContextRevision(
                task_id=task_id,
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


def delete_field(db: Session, *, task_id: str, key: str) -> None:
    """Remove a task-scoped context field (used to clear internal selections)."""
    row = db.execute(
        select(ScientificContext).where(
            ScientificContext.task_id == task_id,
            ScientificContext.field_key == key,
        )
    ).scalar_one_or_none()
    if row is not None:
        db.delete(row)
        db.flush()


def required_keys(contract: SkillContract) -> list[str]:
    """Required inputs plus required params that have no default."""
    keys = [key for key, spec in contract.inputs.items() if spec.required]
    keys += [
        key
        for key, spec in contract.params.items()
        if spec.required and spec.default is None
    ]
    return keys


def _raw_value(row: ScientificContext | None) -> Any:
    if row is None or not row.value_json:
        return None
    return row.value_json.get("value")


def _value_ok(spec: ParamSpec, value: Any) -> bool:
    try:
        check_param_value(spec, value)
    except SkillContractError:
        return False
    return True


@dataclass(frozen=True)
class Readiness:
    missing_inputs: list[str] = field(default_factory=list)
    missing_any_inputs: list[list[str]] = field(default_factory=list)
    missing_params: list[str] = field(default_factory=list)
    inferred_required: list[str] = field(default_factory=list)
    inferred_values: dict[str, Any] = field(default_factory=dict)
    inputs: dict[str, str] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    defaults_applied: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def missing(self) -> list[str]:
        return (
            self.missing_inputs
            + ["|".join(group) for group in self.missing_any_inputs]
            + self.missing_params
            + self.inferred_required
        )

    @property
    def ready(self) -> bool:
        return not self.missing and self.error is None


def compute_readiness(
    contract: SkillContract,
    ctx_map: dict[str, ScientificContext],
    allowed_roots: list[str],
    *,
    trusted_paths: set[str] | None = None,
) -> Readiness:
    required = set(required_keys(contract))
    trusted = trusted_paths or set()

    inputs: dict[str, str] = {}
    missing_inputs: list[str] = []
    inferred_required: list[str] = []
    inferred_values: dict[str, Any] = {}

    for key, spec in contract.inputs.items():
        row = ctx_map.get(key)
        value = _raw_value(row)
        complete = (
            isinstance(value, str)
            and row is not None
            and row.status in READY_INPUT_STATUSES
            and path_matches_input_spec(spec, value)
            and (path_is_allowed(value, allowed_roots) or value in trusted)
        )
        if complete:
            inputs[key] = str(Path(value).resolve())
        elif row is not None and row.status == "agent_inferred" and isinstance(value, str):
            inferred_required.append(key)
            inferred_values[key] = value
        elif spec.required:
            missing_inputs.append(key)

    missing_any_inputs: list[list[str]] = []
    groups = alternative_groups(contract)
    if groups:
        satisfied_keys = set(inputs) | set(inferred_values)
        for keys in groups:
            if keys and not any(k in satisfied_keys for k in keys):
                missing_any_inputs.append(keys)

    params: dict[str, Any] = {}
    missing_params: list[str] = []
    for key, spec in contract.params.items():
        row = ctx_map.get(key)
        value = _raw_value(row)
        if row is None:
            if key in required:
                missing_params.append(key)
            continue
        if row.status == READY_PARAM_STATUS and _value_ok(spec, value):
            params[key] = value
        elif row.status == "agent_inferred" and key in required:
            if key not in inferred_required:
                inferred_required.append(key)
            inferred_values[key] = value
        elif (
            row.status == "agent_inferred"
            and row.source in ("upstream_summary", "data_inspection")
            and _value_ok(spec, value)
        ):
            # Optional parameter suggested from upstream results is listed in
            # the proposal for explicit user confirmation.
            params[key] = value
        elif key in required:
            missing_params.append(key)

    defaults_applied = [
        key
        for key, spec in contract.params.items()
        if key not in params and spec.default is not None
    ]

    error = None
    if (
        not missing_inputs
        and not missing_any_inputs
        and not missing_params
        and not inferred_required
    ):
        try:
            validate_params(contract, params)
        except SkillContractError as exc:
            error = str(exc)

    return Readiness(
        missing_inputs=missing_inputs,
        missing_any_inputs=missing_any_inputs,
        missing_params=missing_params,
        inferred_required=inferred_required,
        inferred_values=inferred_values,
        inputs=inputs,
        params=params,
        defaults_applied=defaults_applied,
        error=error,
    )


def build_proposal(contract: SkillContract, readiness: Readiness) -> dict[str, Any]:
    defaults: dict[str, Any] = {}
    for key in readiness.defaults_applied:
        spec = contract.params.get(key)
        if spec is not None and spec.default is not None:
            defaults[key] = spec.default
    return {
        "skill": contract.name,
        "inputs": dict(readiness.inputs),
        "params": dict(readiness.params),
        "defaults_applied": list(readiness.defaults_applied),
        "defaults": defaults,
    }
