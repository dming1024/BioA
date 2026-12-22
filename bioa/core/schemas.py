"""Structured schema contracts (Roadmap Phase 6.2)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

from bioa.core.errors import BioAError, ErrorCode


class TaskIntent(BaseModel):
    task_type: str = "unknown"
    research_question: str = ""
    target_skills: list[str] = Field(default_factory=list)
    required_inputs: list[str] = Field(default_factory=list)
    parameters: dict[str, Any] = Field(default_factory=dict)
    missing_information: list[str] = Field(default_factory=list)
    confidence: float = 0.0

    @field_validator("confidence")
    @classmethod
    def _conf(cls, value: float) -> float:
        value = float(value)
        if not 0.0 <= value <= 1.0:
            raise ValueError("confidence must be within [0, 1]")
        return value


class AnalysisPlanStep(BaseModel):
    step_id: str
    skill: str
    title: str = ""
    depends_on: list[str] = Field(default_factory=list)
    condition: str | None = None
    inputs: dict[str, str] = Field(default_factory=dict)
    parameters: dict[str, Any] = Field(default_factory=dict)
    status: str = "pending"


class AnalysisPlan(BaseModel):
    plan_id: str = "plan"
    task_type: str = "analysis"
    research_question: str = ""
    dataset_name: str = ""
    detected_data: str = ""
    experimental_design: str = ""
    expression_type: str = ""
    skill: str = ""
    skill_version: str = ""
    method: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    input_adaptation: str = ""
    warnings: list[str] = Field(default_factory=list)
    steps: list[AnalysisPlanStep] = Field(default_factory=list)
    status: str = "waiting_approval"

    def render_card(self) -> str:
        params = "\n".join(f"{k} = {v}" for k, v in self.parameters.items()) or "(defaults)"
        warnings = "\n".join(f"- {w}" for w in self.warnings) or "No major issues detected."
        lines = [
            "BioA Analysis Plan",
            "",
            f"Task: {self.research_question or self.task_type}",
            f"Dataset: {self.dataset_name or 'NA'}",
            f"Detected Data: {self.detected_data or 'NA'}",
            f"Experimental Design: {self.experimental_design or 'NA'}",
            f"Expression Type: {self.expression_type or 'NA'}",
            f"Selected Skill: {self.skill}",
            f"Method: {self.method or 'auto'}",
            "",
            "Parameters:",
            params,
            "",
            f"Input Adaptation: {self.input_adaptation or 'None'}",
            "",
            "Warnings:",
            warnings,
            "",
            "[Confirm and Run] [Modify Plan] [Cancel]",
        ]
        if len(self.steps) > 1:
            lines.insert(6, "Workflow Steps: " + " -> ".join(s.skill for s in self.steps))
        return "\n".join(lines)


def validate_intent_against_registry(intent: TaskIntent | dict[str, Any], registry: Any) -> TaskIntent:
    """Validate an LLM-produced intent; unknown skills are rejected (never invented)."""
    if isinstance(intent, dict):
        try:
            intent = TaskIntent.model_validate(intent)
        except Exception as exc:
            raise BioAError(
                ErrorCode.SCHEMA_ERROR, "LLM 输出的任务意图不符合 Schema",
                technical_details=str(exc),
            ) from exc
    if not isinstance(intent, TaskIntent):
        raise BioAError(
            ErrorCode.SCHEMA_ERROR, "LLM 输出的任务意图必须是 JSON 对象",
            technical_details=f"got {type(intent).__name__}",
        )
    unknown = [s for s in intent.target_skills if s not in registry]
    if unknown:
        raise BioAError(
            ErrorCode.SKILL_NOT_FOUND,
            f"LLM 选择了未注册的技能：{unknown}",
            technical_details=f"available={registry.names()}",
        )
    return intent
