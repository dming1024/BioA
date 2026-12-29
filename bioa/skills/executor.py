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

from bioa.agent.progress import emit_progress
from bioa.core.errors import diagnose_failure
from bioa.skills.base import (
    BaseSkill,
    DeclarativeSkill,
    LifecycleStage,
    SkillContext,
    SkillResult,
    SkillStatus,
    contract_hash,
    preflight_blockers,
    validate_contract,
)
from bioa.skills.contract import SkillContract, SkillContractError
from bioa.validation.verdict import build_verdict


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

        def _early_failure(
            block_errors: list[str], *, stage: str, params: dict | None = None
        ) -> SkillResult:
            verdict = build_verdict(
                blockers=block_errors,
                declared_constraints=contract.scientific_constraints,
                preconditions=contract.preconditions,
                stage=stage,
            ).to_dict()
            guidance = diagnose_failure(
                errors=block_errors, stage=stage
            ).to_dict()
            return SkillResult(
                status=SkillStatus.FAILED,
                skill_name=contract.name,
                skill_version=contract.version,
                errors=list(block_errors),
                params=dict(params or {}),
                constraint_verdict=verdict,
                failure_guidance=guidance,
                provenance={
                    "skill": contract.name,
                    "skill_version": contract.version,
                    "contract_sha256": contract_hash(contract),
                    "constraint_verdict": verdict,
                    "scientific_constraints": list(contract.scientific_constraints),
                    "failure_guidance": guidance,
                    "lifecycle": transitions,
                },
            )

        errors = validate_contract(contract)
        if errors:
            transition(LifecycleStage.FAILED)
            return _early_failure(errors, stage="contract_validation")
        transition(LifecycleStage.CONTRACT_VALIDATED)

        skill: BaseSkill = self._skill_factory(contract)
        input_errors = skill.validate_inputs(context)
        if input_errors:
            transition(LifecycleStage.FAILED)
            return _early_failure(input_errors, stage="input_validation")
        try:
            resolved_params = skill.validate_parameters(context.params)
        except SkillContractError as exc:
            transition(LifecycleStage.FAILED)
            return _early_failure(
                [str(exc)], stage="parameter_validation", params=context.params
            )
        context.params = dict(resolved_params)
        # Deterministic pre-flight gate: preconditions, scientific constraints,
        # matrix semantics and design identifiability are evaluated BEFORE the
        # RUNNING/R stage.  Blockers therefore prevent any R execution.
        emit_progress(
            "qc",
            f"执行前质控：{contract.name}",
            detail="检查输入、参数与实验设计",
        )
        pre_blockers, pre_warnings = preflight_blockers(
            contract, params=resolved_params, inputs=context.inputs
        )
        verdict = build_verdict(
            blockers=pre_blockers,
            warnings=pre_warnings,
            declared_constraints=contract.scientific_constraints,
            preconditions=contract.preconditions,
            stage="preflight",
        ).to_dict()
        if pre_blockers:
            transition(LifecycleStage.FAILED)
            guidance = diagnose_failure(
                errors=pre_blockers, stage="preflight"
            ).to_dict()
            result = SkillResult(
                status=SkillStatus.FAILED,
                skill_name=contract.name,
                skill_version=contract.version,
                errors=list(pre_blockers),
                warnings=list(pre_warnings),
                params=dict(resolved_params),
                constraint_verdict=verdict,
                failure_guidance=guidance,
                provenance={
                    "skill": contract.name,
                    "skill_version": contract.version,
                    "contract_sha256": contract_hash(contract),
                    "params": dict(resolved_params),
                    "constraint_verdict": verdict,
                    "scientific_constraints": list(contract.scientific_constraints),
                    "failure_guidance": guidance,
                    "lifecycle": transitions,
                },
            )
            result.lifecycle = list(transitions)
            return result

        transition(LifecycleStage.INPUT_VALIDATED)
        transition(LifecycleStage.READY)
        transition(LifecycleStage.RUNNING)

        emit_progress(
            "run",
            f"执行 R 技能：{contract.name}",
            detail="启动分析脚本",
        )
        context.preflight_checked = True
        result = skill.execute(context)

        transition(LifecycleStage.OUTPUT_VALIDATION)
        emit_progress(
            "validate",
            f"校验输出：{contract.name}",
            detail="检查产物完整性与科学 QC",
        )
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
        result.lifecycle = list(transitions)
        if not result.constraint_verdict:
            result.constraint_verdict = verdict
        result.provenance.setdefault("constraint_verdict", result.constraint_verdict)
        result.provenance.setdefault(
            "scientific_constraints", list(contract.scientific_constraints)
        )
        # Propagate declared/preflight warnings even if the skill did not
        # re-check constraints (keeps warnings deterministic and complete).
        if result.status in (SkillStatus.SUCCESS, SkillStatus.PARTIAL_SUCCESS):
            merged = list(dict.fromkeys(list(pre_warnings) + list(result.warnings)))
            if merged != result.warnings:
                result.warnings = merged
                result.constraint_verdict = {
                    **result.constraint_verdict,
                    "warnings": merged,
                    "decision": (
                        "block"
                        if result.constraint_verdict.get("blockers")
                        else ("warn" if merged else "allow")
                    ),
                }
                result.provenance["constraint_verdict"] = result.constraint_verdict
        if result.status in (SkillStatus.FAILED, SkillStatus.INVALID_RESULT):
            if not result.failure_guidance:
                stage = (
                    "output_validation"
                    if result.status == SkillStatus.INVALID_RESULT
                    else "execution"
                )
                guidance = diagnose_failure(
                    errors=result.errors or result.stderr or result.stdout,
                    stage=stage,
                ).to_dict()
                result.failure_guidance = guidance
                result.provenance["failure_guidance"] = guidance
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
