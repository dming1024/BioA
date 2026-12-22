"""Tests for Phase 7: workflow engine safety, conditions, resume and cancellation."""

from __future__ import annotations

import pytest

from bioa.core.workflow import (
    WorkflowEngine,
    WorkflowError,
    build_workflow_plan,
    bulk_rnaseq_workflow,
)


def _plan():
    return build_workflow_plan(
        "test workflow",
        [
            {"step_id": "a", "skill": "explore_data"},
            {"step_id": "b", "skill": "differential_expression", "depends_on": ["a"]},
            {"step_id": "c", "skill": "enrichment_analysis", "depends_on": ["b"],
             "condition": {"if_significant": True}},
            {"step_id": "d", "skill": "gsea_prerank", "depends_on": ["b"]},
        ],
    )


def test_dag_validation_and_example_workflow():
    plan = _plan()
    assert plan.validate_dag() == ["a", "b", "c", "d"]
    wf = bulk_rnaseq_workflow()
    assert wf.validate_dag()[0] == "explore"
    assert wf.steps[-1].depends_on == ["enrichment", "gsea", "visualize"]
    with pytest.raises(WorkflowError):
        build_workflow_plan("bad", [{"step_id": "a", "skill": "s", "depends_on": ["missing"]}])
    with pytest.raises(WorkflowError):
        build_workflow_plan("cycle", [
            {"step_id": "a", "skill": "s", "depends_on": ["b"]},
            {"step_id": "b", "skill": "s", "depends_on": ["a"]},
        ])


def test_workflow_runs_in_dependency_order_and_records_results(tmp_path):
    calls: list[str] = []

    def runner(step, plan):
        calls.append(step.step_id)
        summary = {"n_significant": 5} if step.step_id == "b" else {"ok": True}
        return {"status": "succeeded", "result_ref": f"res-{step.step_id}", "summary": summary}

    engine = WorkflowEngine(step_runner=runner)
    plan = engine.run(_plan(), state_dir=tmp_path)
    assert calls == ["a", "b", "c", "d"]
    assert plan.status == "succeeded"
    assert all(s.status == "succeeded" for s in plan.steps)
    assert plan.step("b").result_ref == "res-b"
    assert plan.step("b").result_summary["n_significant"] == 5
    assert plan.step("c").started_at and plan.step("c").finished_at
    assert (tmp_path / f"{plan.workflow_id}.json").is_file()


def test_upstream_failure_stops_downstream_and_preserves_partial(tmp_path):
    calls: list[str] = []

    def runner(step, plan):
        calls.append(step.step_id)
        if step.step_id == "b":
            return {"status": "failed", "error": "R error"}
        return {"status": "succeeded", "result_ref": f"res-{step.step_id}"}

    plan = WorkflowEngine(step_runner=runner).run(_plan(), state_dir=tmp_path)
    assert calls == ["a", "b"]
    assert plan.step("a").status == "succeeded"
    assert plan.step("b").status == "failed" and "R error" in plan.step("b").error
    assert plan.step("c").status == "skipped"
    assert plan.step("d").status == "skipped"
    assert "b" in plan.step("c").error
    assert plan.status == "partial"
    assert plan.step("a").result_ref == "res-a"


def test_condition_skips_downstream_and_cascades(tmp_path):
    def runner(step, plan):
        summary = {"n_significant": 0} if step.step_id == "b" else {"ok": True}
        return {"status": "succeeded", "summary": summary}

    plan = WorkflowEngine(step_runner=runner).run(_plan())
    assert plan.step("c").status == "skipped" and "condition" in plan.step("c").error
    assert plan.step("d").status == "succeeded"
    assert plan.status == "partial"


def test_resume_from_checkpoint_does_not_rerun_succeeded_steps(tmp_path):
    calls: list[str] = []
    fail_b = {"flag": True}

    def runner(step, plan):
        calls.append(step.step_id)
        if step.step_id == "b" and fail_b["flag"]:
            return {"status": "failed", "error": "transient"}
        return {"status": "succeeded", "result_ref": f"res-{step.step_id}", "summary": {"n_significant": 2}}

    engine = WorkflowEngine(step_runner=runner)
    plan = _plan()
    first = engine.run(plan, state_dir=tmp_path)
    assert first.step("a").status == "succeeded"
    assert first.step("b").status == "failed"
    assert calls == ["a", "b"]
    fail_b["flag"] = False
    calls.clear()
    second = engine.run(plan, state_dir=tmp_path, resume=True)
    assert calls == ["b", "c", "d"]  # step a not re-run
    assert second.status == "succeeded"
    assert second.step("a").result_ref == "res-a"
    assert all(s.status == "succeeded" for s in second.steps)


def test_cancellation_preserves_completed_and_marks_rest_cancelled():
    done = {"a_done": False}

    def runner(step, plan):
        if step.step_id == "a":
            done["a_done"] = True
        return {"status": "succeeded", "result_ref": f"res-{step.step_id}", "summary": {"n_significant": 1}}

    engine = WorkflowEngine(step_runner=runner)
    plan = engine.run(_plan(), cancel_check=lambda: done["a_done"])
    assert plan.status == "cancelled"
    assert plan.step("a").status == "succeeded"
    assert plan.step("b").status == "cancelled"
    assert plan.step("c").status == "cancelled"
    assert plan.step("d").status == "cancelled"


def test_step_exception_is_contained():
    def runner(step, plan):
        if step.step_id == "a":
            raise RuntimeError("boom")
        return {"status": "succeeded"}

    plan = WorkflowEngine(step_runner=runner).run(_plan())
    assert plan.step("a").status == "failed" and "boom" in plan.step("a").error
    assert plan.step("b").status == "skipped"
    assert plan.status == "failed"
