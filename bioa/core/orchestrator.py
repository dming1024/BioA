"""Unified orchestration helpers (Roadmap Phase 6.1–6.2).

Defines the canonical pipeline stages, deterministic intent construction from
rule-based extraction, and strict validation of LLM-produced intents.  LLM
outputs are only accepted after Pydantic Schema validation and registry
membership checks; natural-language text never enters the execution engine
directly.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from bioa.core.errors import BioAError, ErrorCode
from bioa.core.schemas import AnalysisPlan, TaskIntent, validate_intent_against_registry


class OrchestrationStage(str, Enum):
    INTENT_UNDERSTANDING = "INTENT_UNDERSTANDING"
    DATASET_INSPECTION = "DATASET_INSPECTION"
    CLARIFICATION = "CLARIFICATION"
    SKILL_SELECTION = "SKILL_SELECTION"
    INPUT_ADAPTATION = "INPUT_ADAPTATION"
    PRE_EXECUTION_VALIDATION = "PRE_EXECUTION_VALIDATION"
    ANALYSIS_PLAN = "ANALYSIS_PLAN"
    USER_APPROVAL = "USER_APPROVAL"
    SKILL_EXECUTION = "SKILL_EXECUTION"
    OUTPUT_VALIDATION = "OUTPUT_VALIDATION"
    RESULT_INTERPRETATION = "RESULT_INTERPRETATION"
    VISUALIZATION_REPORT = "VISUALIZATION_REPORT"


ORCHESTRATION_PIPELINE: list[OrchestrationStage] = list(OrchestrationStage)


def intent_from_llm(raw: dict[str, Any] | TaskIntent, registry: Any) -> TaskIntent:
    """Validate raw LLM intent JSON against schema and registry."""
    if isinstance(raw, TaskIntent):
        return validate_intent_against_registry(raw, registry)
    if not isinstance(raw, dict):
        raise BioAError(ErrorCode.SCHEMA_ERROR, "LLM 意图输出必须是 JSON 对象", technical_details=type(raw).__name__)
    try:
        intent = TaskIntent.model_validate(raw)
    except Exception as exc:
        raise BioAError(ErrorCode.SCHEMA_ERROR, "LLM 意图输出未通过 Schema 验证", technical_details=str(exc)) from exc
    return validate_intent_against_registry(intent, registry)


def deterministic_intent(
    content: str | None,
    *,
    registry: Any,
    files: list[dict[str, Any]] | None = None,
    explicit_skill: str | None = None,
) -> TaskIntent:
    """Build a validated TaskIntent using deterministic rules (no LLM)."""
    from bioa.agent.rules import rule_project_extraction

    if explicit_skill is not None and explicit_skill not in registry:
        raise BioAError(
            ErrorCode.SKILL_NOT_FOUND,
            f"指定的技能未注册：{explicit_skill}",
            technical_details=f"available={registry.names()}",
        )
    extraction = rule_project_extraction(
        content, registry=registry, pending=None, last_skill=None, files=files, explicit_skill=explicit_skill,
    )
    skill = extraction.skill
    target_skills = [skill] if skill and skill in registry else []
    params = {p.key: p.value for p in extraction.params}
    required_inputs: list[str] = []
    missing: list[str] = []
    if target_skills:
        contract = registry.get(skill)
        required_inputs = [k for k, spec in contract.inputs.items() if spec.required]
        provided_inputs = {p.key for p in extraction.inputs}
        for key in required_inputs:
            if key not in provided_inputs:
                missing.append(f"input:{key}")
        for key, spec in contract.params.items():
            if spec.required and key not in params and spec.default is None:
                missing.append(f"param:{key}")
    return TaskIntent(
        task_type=extraction.intent or "unknown",
        research_question=(content or "").strip(),
        target_skills=target_skills,
        required_inputs=required_inputs,
        parameters=params,
        missing_information=missing,
        confidence=0.9 if target_skills else 0.3,
    )


def build_plan_from_intent(
    intent: TaskIntent,
    *,
    registry: Any,
    proposal: dict[str, Any] | None = None,
    **plan_kwargs: Any,
) -> AnalysisPlan:
    from bioa.core.plan_card import build_analysis_plan, plan_from_proposal

    if not intent.target_skills:
        raise BioAError(ErrorCode.SKILL_NOT_FOUND, "尚未确定分析技能（target_skills 为空）")
    contract = registry.get(intent.target_skills[0])
    if proposal is not None:
        return plan_from_proposal(
            contract, proposal,
            research_question=plan_kwargs.pop("research_question", intent.research_question),
            **plan_kwargs,
        )
    return build_analysis_plan(
        contract,
        research_question=plan_kwargs.pop("research_question", intent.research_question),
        parameters=plan_kwargs.pop("parameters", intent.parameters),
        **plan_kwargs,
    )
