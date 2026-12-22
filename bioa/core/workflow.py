"""Workflow Engine (Roadmap Phase 7).

Skills are fixed; workflows are flexible.  A ``WorkflowPlan`` is a DAG of fixed
skill steps with dependencies, optional conditions, per-step results and
checkpointing.  Safety guarantees:

* every step is still validated/executed by the fixed skill engine;
* upstream failure (or skip) stops downstream steps;
* user cancellation preserves completed steps (partial results);
* state is checkpointed after every step and can be resumed without
  re-running succeeded steps.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field


class WorkflowError(ValueError):
    pass


class WorkflowStep(BaseModel):
    step_id: str
    skill: str
    title: str = ""
    depends_on: list[str] = Field(default_factory=list)
    condition: dict[str, Any] | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    parameters: dict[str, Any] = Field(default_factory=dict)
    status: str = "pending"  # pending | running | succeeded | failed | skipped | cancelled
    result_ref: str | None = None
    result_summary: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    started_at: str | None = None
    finished_at: str | None = None


class WorkflowPlan(BaseModel):
    workflow_id: str = Field(default_factory=lambda: f"wf-{uuid.uuid5(uuid.NAMESPACE_URL, uuid.uuid4().hex).hex[:12]}")
    research_question: str = ""
    steps: list[WorkflowStep] = Field(default_factory=list)
    dependencies: dict[str, list[str]] = Field(default_factory=dict)
    conditions: list[dict[str, Any]] = Field(default_factory=list)
    status: str = "pending"  # pending | running | succeeded | partial | failed | cancelled
    context: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def step(self, step_id: str) -> WorkflowStep:
        for s in self.steps:
            if s.step_id == step_id:
                return s
        raise KeyError(step_id)

    def dependency_map(self) -> dict[str, list[str]]:
        deps = {s.step_id: list(s.depends_on) for s in self.steps}
        for sid, extra in self.dependencies.items():
            if sid in deps:
                deps[sid] = list(dict.fromkeys(deps[sid] + list(extra)))
        return deps

    def validate_dag(self) -> list[str]:
        ids = [s.step_id for s in self.steps]
        if len(set(ids)) != len(ids):
            raise WorkflowError("duplicate step_id in workflow")
        deps = self.dependency_map()
        known = set(ids)
        for sid, ds in deps.items():
            for d in ds:
                if d not in known:
                    raise WorkflowError(f"step {sid!r} depends on unknown step {d!r}")
        # cycle detection (Kahn)
        indeg = {sid: len(ds) for sid, ds in deps.items()}
        queue = [sid for sid, n in indeg.items() if n == 0]
        order: list[str] = []
        while queue:
            cur = queue.pop(0)
            order.append(cur)
            for sid, ds in deps.items():
                if cur in ds:
                    indeg[sid] -= 1
                    if indeg[sid] == 0:
                        queue.append(sid)
        if len(order) != len(ids):
            raise WorkflowError("workflow contains a dependency cycle")
        return order

    def summary(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "status": self.status,
            "steps": [
                {"step_id": s.step_id, "skill": s.skill, "status": s.status,
                 "depends_on": s.depends_on, "result_ref": s.result_ref, "error": s.error}
                for s in self.steps
            ],
        }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _evaluate_condition(condition: dict[str, Any] | None, plan: WorkflowPlan, step: WorkflowStep) -> bool:
    if not condition:
        return True
    if condition.get("always_run"):
        return True
    if "if_significant" in condition:
        want = bool(condition["if_significant"])
        # inspect upstream summaries for n_significant
        for sid in step.depends_on:
            try:
                up = plan.step(sid)
            except KeyError:
                continue
            n_sig = up.result_summary.get("n_significant")
            if n_sig is not None:
                return (int(n_sig) > 0) == want
        return condition.get("default", True) == True  # noqa: E712
    if "if_status" in condition:
        want = str(condition["if_status"])
        return all(plan.step(sid).status == want for sid in step.depends_on if sid in {s.step_id for s in plan.steps})
    return True


class WorkflowEngine:
    def __init__(self, *, step_runner: Callable[[WorkflowStep, WorkflowPlan], dict[str, Any]] | None = None):
        self.step_runner = step_runner or self._default_step_runner

    def run(
        self,
        plan: WorkflowPlan,
        *,
        state_dir: str | Path | None = None,
        resume: bool = False,
        cancel_check: Callable[[], bool] | None = None,
    ) -> WorkflowPlan:
        order = plan.validate_dag()
        state_root = Path(state_dir) if state_dir else None
        checkpoint = state_root / f"{plan.workflow_id}.json" if state_root else None
        if resume and checkpoint is not None and checkpoint.is_file():
            loaded = WorkflowPlan.model_validate_json(checkpoint.read_text(encoding="utf-8"))
            # preserve newly edited steps while restoring statuses
            loaded_steps = {s.step_id: s for s in loaded.steps}
            for step in plan.steps:
                old = loaded_steps.get(step.step_id)
                if old and old.skill == step.skill and old.status == "succeeded":
                    step.status = "succeeded"
                    step.result_ref = old.result_ref
                    step.result_summary = old.result_summary
                elif old and old.status != "succeeded":
                    step.status = "pending"
                    step.error = None
        else:
            for step in plan.steps:
                if step.status != "succeeded":
                    step.status = "pending"
                    step.error = None
        plan.status = "running"
        plan.updated_at = _now()
        self._checkpoint(plan, checkpoint)

        by_id = {s.step_id: s for s in plan.steps}
        deps = plan.dependency_map()

        for sid in order:
            step = by_id[sid]
            if step.status == "succeeded":
                continue
            if cancel_check is not None and cancel_check():
                plan.status = "cancelled"
                break
            # upstream statuses
            upstream = [by_id[d] for d in deps[sid]]
            bad_up = [u.step_id for u in upstream if u.status in ("failed", "skipped", "cancelled")]
            if bad_up:
                step.status = "skipped"
                step.error = f"upstream step(s) did not succeed: {bad_up}"
                plan.updated_at = _now()
                self._checkpoint(plan, checkpoint)
                continue
            if not _evaluate_condition(step.condition, plan, step):
                step.status = "skipped"
                step.error = "condition not met"
                plan.updated_at = _now()
                self._checkpoint(plan, checkpoint)
                continue
            step.status = "running"
            step.started_at = _now()
            plan.updated_at = _now()
            try:
                outcome = self.step_runner(step, plan) or {}
            except Exception as exc:  # step failure is contained; downstream stops
                outcome = {"status": "failed", "error": str(exc)}
            step.finished_at = _now()
            status = str(outcome.get("status") or "failed").lower()
            if status in ("succeeded", "success", "ok"):
                step.status = "succeeded"
                step.error = None
            elif status in ("partial", "partial_success"):
                step.status = "succeeded"
                step.result_summary.update({"partial": True})
            else:
                step.status = "failed"
                step.error = str(outcome.get("error") or "step failed")
            step.result_ref = outcome.get("result_ref") or outcome.get("result_path")
            summary = outcome.get("summary") or outcome.get("result_summary") or {}
            if isinstance(summary, dict):
                step.result_summary.update(summary)
            if "metrics" in outcome and isinstance(outcome["metrics"], dict):
                step.result_summary.setdefault("metrics", outcome["metrics"])
            plan.updated_at = _now()
            self._checkpoint(plan, checkpoint)
            if cancel_check is not None and cancel_check():
                plan.status = "cancelled"
                break
        else:
            statuses = [s.status for s in plan.steps]
            if all(s == "succeeded" for s in statuses):
                plan.status = "succeeded"
            elif any(s == "succeeded" for s in statuses) and any(s in ("failed", "skipped") for s in statuses):
                plan.status = "partial"
            elif any(s == "failed" for s in statuses):
                plan.status = "failed"
            else:
                plan.status = "succeeded"
        if plan.status in ("running", "cancelled"):
            # broke out due to cancel: keep completed steps, cancel the rest
            for step in plan.steps:
                if step.status == "pending":
                    step.status = "cancelled"
            plan.status = "cancelled"
        plan.updated_at = _now()
        self._checkpoint(plan, checkpoint)
        return plan

    @staticmethod
    def _checkpoint(plan: WorkflowPlan, path: Path | None) -> None:
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(plan.model_dump_json(indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

    def _default_step_runner(self, step: WorkflowStep, plan: WorkflowPlan) -> dict[str, Any]:
        """Execute a step through the fixed SkillExecutor when contract/workspace provided."""
        from bioa.skills.contract import load_contract
        from bioa.skills.executor import SkillExecutor

        ctx = plan.context
        registry = ctx.get("registry")
        if step.skill not in registry:
            return {"status": "failed", "error": f"unknown skill {step.skill!r}"}
        contract = registry.get(step.skill)
        inputs_ctx = (ctx.get("step_inputs") or {}).get(step.step_id) or {}
        missing = [k for k, spec in contract.inputs.items() if spec.required and k not in inputs_ctx]
        if missing:
            return {"status": "failed", "error": f"missing inputs for {step.step_id}: {missing}"}
        workspace = step.inputs.get("workspace") or ctx.get("workspace")
        if workspace is None:
            return {"status": "failed", "error": "no workspace configured for workflow execution"}
        result = SkillExecutor().run(
            contract,
            inputs=inputs_ctx,
            params=step.parameters or {},
            workspace=workspace,
            rscript=ctx.get("rscript"),
            environment=ctx.get("environment"),
        )
        ok = result.status.value in ("SUCCESS", "PARTIAL_SUCCESS")
        return {
            "status": "succeeded" if ok else "failed",
            "error": "; ".join(result.errors) if result.errors else None,
            "result_ref": result.run_workspace,
            "summary": {"status": result.status.value, "warnings": result.warnings,
                        "n_artifacts": len(result.artifacts)},
        }


def build_workflow_plan(
    research_question: str,
    steps: list[dict[str, Any]],
    *,
    workflow_id: str | None = None,
    context: dict[str, Any] | None = None,
) -> WorkflowPlan:
    parsed = [WorkflowStep(**s) for s in steps]
    plan = WorkflowPlan(
        workflow_id=workflow_id or f"wf-{uuid.uuid4().hex[:12]}",
        research_question=research_question,
        steps=parsed,
        context=dict(context or {}),
    )
    plan.validate_dag()
    return plan


def bulk_rnaseq_workflow(
    research_question: str = "Bulk RNA-seq discovery workflow",
    *,
    de_params: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> WorkflowPlan:
    """Canonical Bulk RNA-seq workflow: explore → DE → enrichment → GSEA → visualization/report."""
    steps = [
        {"step_id": "explore", "skill": "explore_data", "title": "Data exploration", "parameters": {}},
        {"step_id": "de", "skill": "differential_expression", "title": "Differential expression",
         "depends_on": ["explore"], "parameters": dict(de_params or {})},
        {"step_id": "enrichment", "skill": "enrichment_analysis", "title": "Enrichment analysis",
         "depends_on": ["de"], "parameters": {}},
        {"step_id": "gsea", "skill": "gsea_prerank", "title": "GSEA",
         "depends_on": ["de"], "parameters": {}},
        {"step_id": "visualize", "skill": "visualize_de", "title": "Visualization",
         "depends_on": ["de"], "parameters": {}},
        {"step_id": "report", "skill": "report_generation", "title": "Report generation",
         "depends_on": ["enrichment", "gsea", "visualize"], "parameters": {}},
    ]
    return build_workflow_plan(research_question, steps, context=context)
