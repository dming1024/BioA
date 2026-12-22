"""Skill Execution Engine with explicit lifecycle (Roadmap Phase 2.2).

Wraps ``BaseSkill`` implementations with a deterministic state machine::

    DISCOVERED -> REGISTERED -> CONTRACT_VALIDATED -> INPUT_VALIDATED
      -> READY -> RUNNING -> OUTPUT_VALIDATION -> COMPLETED | FAILED

A skill whose contract or inputs fail validation is never executed.  Every
transition is timestamped and attached to ``SkillResult.provenance`` so the
execution record is auditable and reproducible.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from bioa.skills.base import (
    BaseSkill,
    DeclarativeSkill,
    LifecycleStage,
    SkillContext,
    SkillResult,
    SkillStatus,
    contract_hash,
    validate_contract,
)
from bioa.skills.contract import SkillContract, SkillContractError


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SkillExecutor:
    """Executes a declarative skill with contract/input/output validation."""

    def __init__(self, skill_factory=None):
        self._skill_factory = skill_factory or DeclarativeSkill

    def execute(self, contract: SkillContract, context: SkillContext) -> SkillResult:
        transitions: list[dict[str, str]] = []

        def transition(stage: LifecycleStage) -> None:
            transitions.append({"stage": stage.value, "at": _now()})

        transition(LifecycleStage.DISCOVERED)
        transition(LifecycleStage.REGISTERED)

        errors = validate_contract(contract)
        if errors:
            transition(LifecycleStage.FAILED)
            return SkillResult(
                status=SkillStatus.FAILED,
                skill_name=contract.name,
                skill_version=contract.version,
                errors=errors,
                provenance={
                    "skill": contract.name,
                    "skill_version": contract.version,
                    "contract_sha256": contract_hash(contract),
                    "lifecycle": transitions,
                },
            )
        transition(LifecycleStage.CONTRACT_VALIDATED)

        skill: BaseSkill = self._skill_factory(contract)
        input_errors = skill.validate_inputs(context)
        if input_errors:
            transition(LifecycleStage.FAILED)
            return SkillResult(
                status=SkillStatus.FAILED,
                skill_name=contract.name,
                skill_version=contract.version,
                errors=list(input_errors),
                provenance={
                    "skill": contract.name,
                    "skill_version": contract.version,
                    "contract_sha256": contract_hash(contract),
                    "lifecycle": transitions,
                },
            )
        try:
            skill.validate_parameters(context.params)
        except SkillContractError as exc:
            transition(LifecycleStage.FAILED)
            return SkillResult(
                status=SkillStatus.FAILED,
                skill_name=contract.name,
                skill_version=contract.version,
                errors=[str(exc)],
                provenance={
                    "skill": contract.name,
                    "skill_version": contract.version,
                    "contract_sha256": contract_hash(contract),
                    "lifecycle": transitions,
                },
            )
        transition(LifecycleStage.INPUT_VALIDATED)
        transition(LifecycleStage.READY)
        transition(LifecycleStage.RUNNING)

        result = skill.execute(context)

        transition(LifecycleStage.OUTPUT_VALIDATION)
        if result.status == SkillStatus.SUCCESS:
            result = skill.validate_outputs(result)
        if result.status in (SkillStatus.SUCCESS, SkillStatus.PARTIAL_SUCCESS):
            transition(LifecycleStage.COMPLETED)
        else:
            transition(LifecycleStage.FAILED)
        result.provenance["lifecycle"] = transitions
        result.provenance.setdefault("skill", contract.name)
        result.provenance.setdefault("skill_version", contract.version)
        result.provenance.setdefault("contract_sha256", contract_hash(contract))
        return result

    def run(
        self,
        contract: SkillContract,
        *,
        inputs: dict[str, Any],
        params: dict[str, Any],
        workspace: Any,
        rscript: str | None = None,
        extra_env: dict[str, str] | None = None,
        timeout: float | None = None,
        environment: dict[str, Any] | None = None,
        dataset_id: str | None = None,
        upstream_result_ids: list[str] | None = None,
        llm_provider: str | None = None,
        llm_model: str | None = None,
    ) -> SkillResult:
        from pathlib import Path

        context = SkillContext(
            inputs={k: Path(v) for k, v in inputs.items()},
            params=dict(params),
            workspace=workspace,
            rscript=rscript,
            extra_env=extra_env,
            timeout=timeout,
            environment=environment,
            dataset_id=dataset_id,
            upstream_result_ids=list(upstream_result_ids or []),
            llm_provider=llm_provider,
            llm_model=llm_model,
        )
        return self.execute(contract, context)
