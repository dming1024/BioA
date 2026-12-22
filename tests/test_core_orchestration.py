"""Tests for Phase 6: orchestration, schemas, clarification, state, context, plan card."""

from __future__ import annotations

from pathlib import Path

import pytest

from bioa.core.clarification import ClarificationManager
from bioa.core.context import ContextManager, ContextScope
from bioa.core.errors import BioAError, ErrorCode, classify_error
from bioa.core.orchestrator import (
    ORCHESTRATION_PIPELINE,
    OrchestrationStage,
    build_plan_from_intent,
    deterministic_intent,
    intent_from_llm,
)
from bioa.core.plan_card import build_analysis_plan, plan_from_proposal
from bioa.core.schemas import AnalysisPlanStep, TaskIntent, validate_intent_against_registry
from bioa.core.state import InvalidTransition, TaskState, TaskStateMachine
from bioa.data import DatasetSpec
from bioa.data.interview import ClarificationQuestion
from bioa.skills.registry import discover

SKILLS = Path(__file__).resolve().parents[1] / "skills"


def _registry():
    return discover(SKILLS)


def test_error_taxonomy_and_classification():
    err = BioAError(ErrorCode.PARAMETER_ERROR, "参数错误", technical_details="padj_cutoff=-1")
    data = err.to_dict()
    assert data["code"] == "PARAMETER_ERROR"
    assert data["recovery_suggestion"]
    assert data["retry_policy"]["retryable"] is False
    assert isinstance(err, Exception)
    e2 = classify_error(FileNotFoundError("x"))
    assert e2.code == ErrorCode.DATA_ERROR
    e3 = classify_error(TimeoutError("timed out"))
    assert e3.code == ErrorCode.EXECUTION_ERROR and e3.retryable is True and e3.retry_policy["max_retries"] == 1
    e4 = classify_error(ValueError("adaptation failed"))
    assert e4.code == ErrorCode.ADAPTER_ERROR


def test_llm_intent_schema_and_registry_validation():
    reg = _registry()
    intent = intent_from_llm(
        {"task_type": "run_analysis", "research_question": "DE", "target_skills": ["differential_expression"],
         "parameters": {"contrast": "a_vs_b"}, "confidence": 0.9},
        reg,
    )
    assert isinstance(intent, TaskIntent)
    assert intent.target_skills == ["differential_expression"]
    with pytest.raises(BioAError) as exc:
        intent_from_llm({"task_type": "x", "target_skills": ["made_up_skill"], "confidence": 0.5}, reg)
    assert exc.value.code == ErrorCode.SKILL_NOT_FOUND
    with pytest.raises(BioAError) as exc2:
        intent_from_llm({"target_skills": [], "confidence": 5.0}, reg)
    assert exc2.value.code == ErrorCode.SCHEMA_ERROR
    with pytest.raises(BioAError):
        validate_intent_against_registry("not json", reg)
    with pytest.raises(BioAError):
        deterministic_intent("hello", registry=reg, explicit_skill="nonexistent")


def test_deterministic_intent_and_pipeline_stages():
    reg = _registry()
    intent = deterministic_intent(
        "请对 treated 和 control 做差异分析，contrast 为 treated_vs_control",
        registry=reg,
    )
    assert intent.target_skills == ["differential_expression"]
    assert intent.task_type in ("run_analysis", "unclear", "modify_analysis")
    assert "contrast" in intent.parameters
    assert intent.confidence == 0.9
    assert ORCHESTRATION_PIPELINE[0] == OrchestrationStage.INTENT_UNDERSTANDING
    assert ORCHESTRATION_PIPELINE[-1] == OrchestrationStage.VISUALIZATION_REPORT


def test_task_state_machine_transitions_and_recovery():
    sm = TaskStateMachine()
    assert sm.state == TaskState.IDLE
    sm.transition(TaskState.INSPECTING, reason="files found")
    sm.transition(TaskState.CLARIFYING, reason="need scale")
    sm.transition(TaskState.PLANNING)
    sm.transition(TaskState.WAITING_APPROVAL)
    sm.transition(TaskState.RUNNING)
    sm.transition(TaskState.VALIDATING)
    sm.transition(TaskState.PRESENTING)
    sm.transition(TaskState.COMPLETED)
    assert sm.state == TaskState.COMPLETED
    prog = sm.progress()
    assert prog["steps"][0] == "IDLE" and prog["steps"][-1] == "COMPLETED"
    with pytest.raises(InvalidTransition):
        sm.transition(TaskState.RUNNING)  # from COMPLETED not allowed
    sm2 = TaskStateMachine()
    sm2.transition(TaskState.INSPECTING)
    sm2.fail("bad data")
    assert sm2.state == TaskState.FAILED
    sm2.transition(TaskState.CLARIFYING)
    assert sm2.state == TaskState.CLARIFYING


def test_clarification_manager_principles():
    mgr = ClarificationManager()
    q1 = ClarificationQuestion(id="expression_scale", field="expression_scale", question="counts or TPM?")
    q2 = ClarificationQuestion(id="experimental_design", field="experimental_design", question="groups?")
    assert mgr.add_question(q1) is True
    assert mgr.add_question(q1) is False  # no duplicate pending
    assert mgr.add_question(q2) is True
    # one at a time
    assert mgr.next_question().id == "expression_scale"
    mgr.answer("expression_scale", "counts")
    assert mgr.is_confirmed("expression_scale")
    assert mgr.add_question(q1) is False  # never re-ask confirmed
    assert mgr.next_question().id == "experimental_design"
    mgr.answer("experimental_design", {"groups": {"a": ["s1"], "b": ["s2"]}})
    assert mgr.next_question() is None
    assert mgr.pending_fields() == []
    mgr.revise("expression_scale", "tpm")
    assert mgr.confirmed["expression_scale"] == "tpm"
    assert any(h["action"] == "revise" for h in mgr.history)
    mgr.mark_uncertain("batch")
    assert "batch" in mgr.uncertain
    spec = DatasetSpec()
    mgr.apply_to_dataset_spec(spec)
    assert spec.expression_scale == "tpm"
    assert spec.is_confirmed("expression_scale")
    restored = ClarificationManager.from_dict(mgr.to_dict())
    assert restored.confirmed["expression_scale"] == "tpm"


def test_layered_context_resolves_followups_without_rerunning_stats():
    ctx = ContextManager.from_legacy_memory({
        "project_name": "demo",
        "last_skill": "differential_expression",
        "summary:differential_expression": {"n_significant": 12, "contrast": "a_vs_b"},
        "params:differential_expression": {"method": "limma"},
        "style": {"theme": "classic"},
    })
    assert ctx.get(ContextScope.PROJECT, "project_name") == "demo"
    assert ctx.get(ContextScope.ANALYSIS, "summary:differential_expression")["n_significant"] == 12

    style_ref = ctx.resolve_reference("换成 Nature 风格", last_skill="differential_expression")
    assert style_ref["scope"] == "presentation"
    assert style_ref["action"] == "modify_presentation"
    assert style_ref["rerun_statistics"] is False
    assert style_ref["skill"] == "differential_expression"

    gsea_ref = ctx.resolve_reference("对刚才的差异基因做 GSEA", last_skill="differential_expression")
    assert gsea_ref["scope"] == "analysis"
    assert gsea_ref["action"] == "downstream_analysis"
    assert gsea_ref["skill"] == "gsea_prerank"
    assert gsea_ref["upstream_skill"] == "differential_expression"
    assert gsea_ref["upstream_summary"]["n_significant"] == 12

    ctx.record_analysis("differential_expression", result_id="res-9", summary={"n_significant": 3})
    ctx.record_presentation(figure_id="fig-1", style={"theme": "nature"})
    snap = ctx.snapshot()
    ctx2 = ContextManager.from_snapshot(snap)
    assert ctx2.get(ContextScope.PRESENTATION, "latest_figure") == "fig-1"
    assert ctx2.get(ContextScope.ANALYSIS, "latest_result_id:differential_expression") == "res-9"
    new_ref = ctx2.resolve_reference("其他问题")
    assert new_ref["action"] == "new_task"


def test_plan_card_rendering_and_plan_from_proposal():
    reg = _registry()
    contract = reg.get("differential_expression")
    plan = build_analysis_plan(
        contract,
        research_question="Differential Expression Analysis",
        dataset_name="expression.xlsx",
        detected_data="Gene × Sample Matrix",
        experimental_design="Drug vs Control",
        expression_type="Raw Counts",
        parameters={"method": "limma", "padj_cutoff": 0.05, "lfc_cutoff": 1.0, "style": {"theme": "nature"}},
        input_adaptation="Excel → Standard Counts Matrix",
        warnings=["No major issues detected."],
    )
    card = plan.render_card()
    for needle in (
        "BioA Analysis Plan", "Differential Expression Analysis", "expression.xlsx",
        "Gene × Sample Matrix", "Drug vs Control", "Raw Counts",
        "Selected Skill: differential_expression", "Method: limma",
        "padj_cutoff = 0.05", "lfc_cutoff = 1.0", "Excel → Standard Counts Matrix",
        "No major issues detected.", "[Confirm and Run] [Modify Plan] [Cancel]",
    ):
        assert needle in card
    assert "style" not in plan.parameters

    proposal = {
        "skill": "differential_expression",
        "inputs": {"counts": "/tmp/counts.csv", "group": "/tmp/group.csv"},
        "params": {"contrast": "drug_vs_ctrl", "method": "auto"},
        "defaults": {"padj_cutoff": 0.05, "lfc_cutoff": 1.0},
        "warnings": ["需要适配"],
        "adaptation": [{"source": "/tmp/counts.xlsx", "output": "/tmp/normalized/counts.csv",
                        "ops": [{"op": "transpose_table", "params": {}}]}],
    }
    p2 = plan_from_proposal(contract, proposal, research_question="DE", experimental_design="drug vs ctrl")
    assert p2.parameters["padj_cutoff"] == 0.05
    assert "transpose_table" in p2.input_adaptation or "矩阵转置" in p2.input_adaptation
    assert "转置" in p2.render_card()
    assert p2.skill == "differential_expression"

    intent = deterministic_intent("对 treated 和 control 做差异分析，contrast 为 treated_vs_control", registry=reg)
    p3 = build_plan_from_intent(intent, registry=reg, proposal=proposal)
    assert p3.skill == "differential_expression"
