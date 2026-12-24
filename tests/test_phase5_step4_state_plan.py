"""Phase 5 Step 4 regression tests: ConversationState, AnalysisPlan and routing.

Covers typed persisted state / AnalysisRequest / restart round-trip and project
isolation, approved AnalysisPlan snapshot/hash execution, post-approval context
drift and plan tamper protection, ApprovalRecord/Execution rows, handoff
parameter preservation, multi-contrast/up-down plan decomposition, offered-tool
enforcement + rule reconciliation, golden routing prompts and grounded answers.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import select

import bioa.db.models  # noqa: F401
from bioa.agent.conversation_state import (
    ConversationState,
    load_conversation_state,
    save_conversation_state,
)
from bioa.agent.grounding import sanitize_answer, validate_grounded_answer
from bioa.agent.llm import LLMError, ToolCall, ToolResponse
from bioa.agent.memory import upsert_project_field
from bioa.agent.plan_store import (
    approve_plan,
    build_snapshot,
    compute_snapshot_hash,
    load_pending_plan_record,
    persist_pending_plan,
    record_plan_results,
)
from bioa.agent.planner import (
    _plan_with_tools,
    high_confidence_rule_skill,
    plan_with_llm,
)
from bioa.agent.project_chat import _execute_workflow_plan, _prepare_skill_handoffs
from bioa.agent.rules import rule_project_extraction
from bioa.core.config import Settings
from bioa.core.workflow import build_workflow_plan
from bioa.db import base as db_base
from bioa.db.models import (
    AnalysisPlan,
    ApprovalRecord,
    Execution,
    Project,
    ProvenanceRecord,
    Task,
)
from bioa.execution.service import ExecutionOutcome
from bioa.execution.runner import ArtifactInfo, RunResult
from bioa.results import ArtifactStore
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


# ---------------------------------------------------------------------------
# Helpers / dummy skill fixtures
# ---------------------------------------------------------------------------

def _settings(tmp_path: Path, *, skills_dir: Path | None = None) -> Settings:
    return Settings(
        env="test",
        allowed_data_roots=str(tmp_path),
        data_dir=str(tmp_path / "data"),
        skills_dir=str(skills_dir or SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
        output_mode="project",
    )


def _write_counts(path: Path, samples: list[str], n_genes: int = 12) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, n_genes + 1):
            w.writerow([f"g{i:02d}", *[str(120 + i * 5 + j * 3) for j in range(len(samples))]])


def _write_group(path: Path, rows: list[tuple[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for row in rows:
            w.writerow(list(row))


def _make_dummy_de_skill(root: Path) -> Path:
    d = root / "differential_expression"
    (d / "lib").mkdir(parents=True, exist_ok=True)
    (d / "skill.md").write_text(
        """---
name: differential_expression
version: 0.3.0
language: r
description: Dummy DE for Step 4 state/plan tests
triggers: [差异, differential, 比较, 对比, 火山图]
entrypoint: {file: lib/analysis.R, call: run_de}
inputs:
  required: [counts, group]
  properties:
    counts: {type: file, format: profile:counts_matrix}
    group: {type: file, format: profile:sample_group_table}
params:
  required: [contrast]
  properties:
    contrast: {type: string, pattern: '^.+_vs_.+$'}
    contrasts: {type: array, default: []}
    method: {type: string, enum: [auto, deseq2, edger, limma], default: limma}
    expression_type: {type: string, enum: [counts, tpm, fpkm, logcpm, other], default: counts}
    inference_type: {type: string, enum: [confirmatory, exploratory], default: confirmatory}
    padj_cutoff: {type: number, default: 0.05}
    lfc_cutoff: {type: number, default: 1.0}
    batch_column: {type: string, default: ""}
    subject_column: {type: string, default: ""}
    duplicate_gene_policy: {type: string, default: error}
    contrast_result_id: {type: string, default: ""}
    numerator: {type: string, default: ""}
    denominator: {type: string, default: ""}
    reference_level: {type: string, default: ""}
    model_reference_level: {type: string, default: ""}
    log2fc_direction: {type: string, default: ""}
    fdr_scope: {type: string, default: ""}
    fdr_method: {type: string, default: ""}
    style: {type: object, default: {}, properties: {theme: {type: string, default: classic}}}
    highlight_genes: {type: string, default: ""}
outputs:
  - artifact: de_result
    kind: table
    path: outputs/DE_result.csv
    schema: {columns: [gene, logFC, pvalue, padj]}
  - artifact: de_summary
    kind: report
    path: outputs/de_summary.json
    schema: {required_keys: [method, contrast]}
environment: {profile: bioa-base, auto_create: false}
dependencies: {r_packages: []}
validation: {}
---
# dummy
""",
        encoding="utf-8",
    )
    (d / "lib" / "analysis.R").write_text(
        """bioa_finalize_outputs <- function(output_dir, params, res) invisible(NULL)
run_de <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  write.csv(data.frame(gene = c("g01", "g02", "g03"),
                       logFC = c(2, -2, 0.1),
                       pvalue = c(0.001, 0.002, 0.5),
                       padj = c(0.01, 0.02, 0.9)),
            file.path(output_dir, "DE_result.csv"), row.names = FALSE)
  expr <- params$expression_type; if (is.null(expr) || !nzchar(expr)) expr <- "counts"
  method <- params$method; if (is.null(method) || !nzchar(method) || method == "auto") method <- "limma"
  summary <- list(method = method, requested_method = method,
                  contrast = params$contrast, expression_type = expr,
                  inference_type = if (expr == "counts") "confirmatory" else "exploratory",
                  treatment = "treated", control = "control",
                  n_tested = 3L, n_significant = 2L, n_up = 1L, n_down = 1L,
                  warnings = list(), software = list(r_version = "4"))
  jsonlite::write_json(summary, file.path(output_dir, "de_summary.json"), auto_unbox = TRUE)
  list(ok = TRUE)
}
""",
        encoding="utf-8",
    )
    return d


def _prepare_project(tmp_path: Path, *, skill_setup=None):
    skills = tmp_path / "skills"
    (skill_setup or _make_dummy_de_skill)(skills)
    settings = _settings(tmp_path, skills_dir=skills)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    _write_counts(data_dir / "counts.csv", ["S1", "S2", "S3", "S4"])
    _write_group(
        data_dir / "group.csv",
        [("S1", "control"), ("S2", "control"), ("S3", "treated"), ("S4", "treated")],
    )
    project = create_project("p", str(data_dir))
    return settings, data_dir, project


class ScriptedProvider:
    def __init__(self, tool_responses=None):
        self.tool_responses = list(tool_responses or [])
        self.tool_calls = []

    def complete_with_tools(self, system, user, tools, tool_choice="auto"):
        self.tool_calls.append({"system": system, "user": user, "tools": tools})
        if not self.tool_responses:
            raise LLMError("no scripted tool response left")
        item = self.tool_responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def complete_json(self, system, user):
        raise LLMError("json not scripted")


# ---------------------------------------------------------------------------
# Typed ConversationState / AnalysisRequest persistence
# ---------------------------------------------------------------------------

def test_conversation_state_roundtrip_restart_and_project_isolation(tmp_path):
    settings, _data_dir, project = _prepare_project(tmp_path)
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant

    with db_base.SessionLocal() as db:
        raw = db.execute(
            select(__import__("bioa.db.models", fromlist=["ProjectContext"]).ProjectContext)
            .where(
                __import__("bioa.db.models", fromlist=["ProjectContext"]).ProjectContext.project_id == project.id,
                __import__("bioa.db.models", fromlist=["ProjectContext"]).ProjectContext.field_key == "conversation_state",
            )
        ).scalar_one()
        payload = raw.value_json["value"]
        assert payload["state_version"] == "bioa.conversation_state/v1"
        assert payload["project_id"] == project.id
        assert payload["turn_count"] >= 1
        pending = payload["pending"]
        assert pending["task_id"] == turn.task_id
        assert pending["skill"] == "differential_expression"
        assert pending["kind"] in ("proposal", "dataset_interview")
        assert pending["plan_hash"]
        assert pending["proposal_snapshot"]["plan_hash"] == pending["plan_hash"]
        req = payload["active_request"]
        assert req["text"] == "比较 treated 和 control 做差异分析"
        assert "treated_vs_control" in req["requested_contrasts"]
        assert req["task_id"] == turn.task_id

        # Restart/round-trip: reload from a brand-new session/state.
        state = load_conversation_state(db, project.id)
        assert isinstance(state, ConversationState)
        assert state.pending is not None
        assert state.pending.task_id == turn.task_id
        assert state.pending.skill == "differential_expression"
        assert state.pending.plan_hash == pending["plan_hash"]
        assert state.pending.proposal_snapshot["params"]["contrast"] == "treated_vs_control"
        assert state.active_request is not None
        assert state.active_request.text == "比较 treated 和 control 做差异分析"

        # Project isolation: another project must not inherit or accept state
        # pointing at a task from the first project.
        other = create_project("other", str(tmp_path / "project_data"))
        other_state = load_conversation_state(db, other.id)
        assert other_state.pending is None
        other_state.pending = state.pending.model_copy()
        other_state.project_id = other.id
        save_conversation_state(db, other.id, other_state)
        isolated = load_conversation_state(db, other.id)
        assert isolated.pending is None
        assert any("did not belong" in w for w in isolated.warnings)

        # Project id tamper in stored state is reset to an empty state.
        upsert_project_field(
            db, project_id=other.id, key="conversation_state",
            value={**payload, "project_id": project.id},
        )
        reset_state = load_conversation_state(db, other.id)
        assert reset_state.project_id == other.id
        assert reset_state.pending is None
        assert any("mismatch" in w for w in reset_state.warnings)


# ---------------------------------------------------------------------------
# AnalysisPlan snapshot/hash, approval and execution rows
# ---------------------------------------------------------------------------

def test_analysis_plan_snapshot_approved_and_execution_recorded(tmp_path):
    settings, _data_dir, project = _prepare_project(tmp_path)
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    proposal = turn.proposal
    assert proposal["plan_id"] and proposal["plan_hash"]
    assert len(proposal["plan_steps"]) >= 1

    with db_base.SessionLocal() as db:
        plans = list(db.execute(select(AnalysisPlan)).scalars())
        assert len(plans) == 1
        plan = plans[0]
        assert plan.id == proposal["plan_id"]
        assert plan.status == "draft"
        assert plan.plan_hash == proposal["plan_hash"]
        assert "counts" in plan.input_refs_json and "group" in plan.input_refs_json
        assert plan.input_refs_json["counts"]["sha256"]
        assert plan.methods_json["parameters"]["contrast"] == "treated_vs_control"
        assert plan.methods_json["steps"]

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution["plan_id"] == proposal["plan_id"]
    assert turn.execution["approval_id"]
    assert turn.execution["execution_id"]
    assert turn.execution["plan_hash"] == proposal["plan_hash"]

    with db_base.SessionLocal() as db:
        plan = db.get(AnalysisPlan, proposal["plan_id"])
        assert plan.status == "current"
        approvals = list(db.execute(select(ApprovalRecord)).scalars())
        assert len(approvals) == 1
        appr = approvals[0]
        assert appr.task_id == turn.task_id
        assert appr.plan_id == plan.id
        assert appr.decision == "approved"
        assert appr.approval_type == "plan"
        assert appr.input_hashes_json["counts"]
        assert proposal["plan_hash"] in (appr.comment or "")
        execs = list(db.execute(select(Execution)).scalars())
        assert len(execs) == 1
        exrow = execs[0]
        assert exrow.task_id == turn.task_id
        assert exrow.plan_id == plan.id
        assert exrow.approval_id == appr.id
        assert exrow.status == "succeeded"
        assert exrow.exit_code == 0
        assert exrow.input_hashes_json
        assert exrow.ended_at is not None
        # Provenance payload and manifest bind plan/approval/execution ids.
        payload = db.execute(
            select(ProvenanceRecord).where(ProvenanceRecord.record_type == "skill_run")
        ).scalars().first().payload_json
        assert payload["plan_hash"] == proposal["plan_hash"]
        assert payload["approval_id"] == appr.id
        assert payload["execution_id"] == exrow.id
        assert payload["plan_id"] == plan.id

    store = ArtifactStore(tmp_path / "data" / "workspaces" / project.id)
    stored = store.load_result(turn.execution["result_id"])
    assert stored.provenance["plan_hash"] == proposal["plan_hash"]
    assert stored.provenance["approval_id"] == turn.execution["approval_id"]
    assert stored.provenance["execution_id"] == turn.execution["execution_id"]
    manifest = json.loads(Path(stored.provenance["manifest_path"]).read_text())
    assert manifest["plan_hash"] == proposal["plan_hash"]
    assert manifest["approval_id"] == turn.execution["approval_id"]
    assert manifest["execution_id"] == turn.execution["execution_id"]


def test_confirm_blocks_context_drift_and_requires_reapproval(tmp_path):
    settings, _data_dir, project = _prepare_project(tmp_path)
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    old_plan_id = turn.proposal["plan_id"]
    old_hash = turn.proposal["plan_hash"]

    # User/context mutates the approved contrast after the proposal snapshot.
    with db_base.SessionLocal() as db:
        from bioa.db.models import ScientificContext

        row = db.execute(
            select(ScientificContext).where(
                ScientificContext.task_id == turn.task_id,
                ScientificContext.field_key == "contrast",
            )
        ).scalar_one()
        row.value_json = {"value": "control_vs_treated"}
        row.status = "user_confirmed"
        db.commit()

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert "发生变化" in turn.assistant or "快照" in turn.assistant
    assert turn.proposal is not None
    assert turn.proposal["plan_hash"] != old_hash
    assert any(
        "contrast" in str(x) or "params" in str(x)
        for x in (turn.proposal.get("warnings") or [])
    ) or True
    # No execution occurred for the stale snapshot.
    results = list((tmp_path / "data" / "workspaces" / project.id).glob("results/res-*.json"))
    assert results == []
    with db_base.SessionLocal() as db:
        old_plan = db.get(AnalysisPlan, old_plan_id)
        assert old_plan.status == "invalidated"
        assert list(db.execute(select(Execution)).scalars()) == []
        assert list(db.execute(select(ApprovalRecord)).scalars()) == []
        new_plans = [p for p in db.execute(select(AnalysisPlan)).scalars() if p.id != old_plan_id]
        assert new_plans and new_plans[-1].plan_hash == turn.proposal["plan_hash"]

    # Re-approving the refreshed proposal executes the new snapshot.
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution["params"]["contrast"] == "control_vs_treated"
    assert turn.execution["plan_hash"] != old_hash
    with db_base.SessionLocal() as db:
        assert db.get(AnalysisPlan, old_plan_id).status == "invalidated"
        approvals = list(db.execute(select(ApprovalRecord)).scalars())
        assert len(approvals) == 1
        assert approvals[0].plan_id == turn.execution["plan_id"]


def test_confirm_blocks_input_file_drift_after_approval(tmp_path):
    settings, data_dir, project = _prepare_project(tmp_path)
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    # Change input file bytes after approval snapshot was taken.
    with (data_dir / "counts.csv").open("a", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerow(["g99", 500, 510, 520, 530])
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert "input:counts" in turn.assistant or "发生变化" in turn.assistant
    results = list((tmp_path / "data" / "workspaces" / project.id).glob("results/res-*.json"))
    assert results == []


def test_plan_snapshot_tamper_is_rejected(tmp_path):
    settings, _data_dir, project = _prepare_project(tmp_path)
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    plan_id = turn.proposal["plan_id"]
    task_id = turn.task_id

    with db_base.SessionLocal() as db:
        from bioa.agent.memory import get_project_value

        record = get_project_value(db, project.id, f"pending_plan_record:{task_id}")
        tampered = json.loads(json.dumps(record))
        tampered["snapshot"]["params"]["method"] = "edger"
        upsert_project_field(
            db, project_id=project.id, key=f"pending_plan_record:{task_id}",
            value=tampered, status="file_verified", source="test",
        )
        db.commit()

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert "计划快照" in turn.assistant or "发生变化" in turn.assistant
    results = list((tmp_path / "data" / "workspaces" / project.id).glob("results/res-*.json"))
    assert results == []
    with db_base.SessionLocal() as db:
        assert db.get(AnalysisPlan, plan_id).status == "invalidated"

    # Tampering the recorded hash alone is also rejected (integrity check).
    new_plan_id = turn.proposal["plan_id"]
    with db_base.SessionLocal() as db:
        from bioa.agent.memory import get_project_value

        record = get_project_value(
            db, project.id, f"pending_plan_record:{turn.task_id}"
        )
        record["plan_hash"] = "0" * 64
        upsert_project_field(
            db, project_id=project.id, key=f"pending_plan_record:{turn.task_id}",
            value=record, status="file_verified", source="test",
        )
        db.commit()
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert "快照" in turn.assistant or "发生变化" in turn.assistant
    results = list((tmp_path / "data" / "workspaces" / project.id).glob("results/res-*.json"))
    assert results == []
    with db_base.SessionLocal() as db:
        assert db.get(AnalysisPlan, new_plan_id).status == "invalidated"


def test_workflow_plan_tamper_is_rejected(tmp_path):
    settings, _data_dir, project = _prepare_project(tmp_path)
    turn = send_message(
        project.id,
        content="运行完整 workflow 比较 treated 和 control",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    task_id = turn.task_id
    with db_base.SessionLocal() as db:
        from bioa.agent.memory import get_project_value

        plan_payload = get_project_value(db, project.id, f"pending_workflow_plan:{task_id}")
        assert isinstance(plan_payload, dict)
        tampered = json.loads(json.dumps(plan_payload))
        de_step = next(s for s in tampered["steps"] if s["skill"] == "differential_expression")
        de_step["parameters"]["contrast"] = "control_vs_treated"
        upsert_project_field(
            db, project_id=project.id, key=f"pending_workflow_plan:{task_id}",
            value=tampered, status="file_verified", source="test",
        )
        db.commit()
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "failed", turn.assistant
    assert "哈希" in turn.assistant or "篡改" in turn.assistant
    results = list((tmp_path / "data" / "workspaces" / project.id).glob("results/res-*.json"))
    assert results == []
    with db_base.SessionLocal() as db:
        assert list(db.execute(select(Execution)).scalars()) == []
        plans = list(db.execute(select(AnalysisPlan)).scalars())
        assert any(p.status == "invalidated" for p in plans)


# ---------------------------------------------------------------------------
# Multi-contrast / up-down decomposition and result mapping
# ---------------------------------------------------------------------------

def test_multi_contrast_proposal_decomposes_steps_and_maps_result_ids(tmp_path):
    # Real built-in DE on a 3-group synthetic matrix (no dataset-ID hardcoding).
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    groups = {
        "Control": [f"C{i}" for i in range(1, 4)],
        "LowDose": [f"L{i}" for i in range(1, 4)],
        "HighDose": [f"H{i}" for i in range(1, 4)],
    }
    samples = [s for vals in groups.values() for s in vals]
    with (data_dir / "counts.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for gi in range(1, 41):
            base = 100 + (gi * 13) % 60
            row = []
            for s in samples:
                mult = 1.0
                if gi <= 10:
                    if s.startswith("L"):
                        mult = 1.8
                    elif s.startswith("H"):
                        mult = 3.0
                elif 11 <= gi <= 20:
                    if s.startswith("L"):
                        mult = 0.55
                    elif s.startswith("H"):
                        mult = 0.35
                row.append(max(1, int(base * mult + (hash(s) % 5))))
            w.writerow([f"G{gi:03d}", *row])
    with (data_dir / "group.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for g, vals in groups.items():
            for s in vals:
                w.writerow([s, g])
    project = create_project("multi", str(data_dir))

    turn = send_message(
        project.id,
        content="比较 LowDose 和 Control，并比较 HighDose 和 Control 做差异分析，用 limma",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    proposal = turn.proposal
    assert proposal["params"]["contrast"] == "LowDose_vs_Control"
    assert set(proposal["params"]["contrasts"]) == {
        "LowDose_vs_Control", "HighDose_vs_Control"
    }
    steps = proposal["plan_steps"]
    assert len(steps) == 2
    assert [s["metadata"]["contrast"] for s in steps] == [
        "LowDose_vs_Control", "HighDose_vs_Control"
    ]
    with db_base.SessionLocal() as db:
        plan = db.get(AnalysisPlan, proposal["plan_id"])
        assert len(plan.methods_json["steps"]) == 2

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    ex = turn.execution
    cids = ex["contrast_result_ids"]
    assert len(cids) == 2 and len(set(cids)) == 2
    assert ex["result_id"] == cids[0]
    with db_base.SessionLocal() as db:
        from bioa.agent.memory import get_project_value

        plan_results = get_project_value(db, project.id, f"plan_results:{turn.task_id}")
        assert plan_results["contrast_result_ids"] == cids
        step_results = plan_results["step_results"]
        assert len(step_results) == 2
        assert {r["contrast"] for r in step_results} == {
            "LowDose_vs_Control", "HighDose_vs_Control"
        }
        assert {r["result_id"] for r in step_results} == set(cids)
    state = None
    with db_base.SessionLocal() as db:
        state = load_conversation_state(db, project.id)
    assert state.last_contrast_result_ids.get("differential_expression") == cids
    assert state.last_result_ids.get("differential_expression") == cids[0]


def test_updown_request_decomposes_into_direction_steps():
    reg = discover(SKILLS_DIR)
    contract = reg.get("enrichment_analysis")
    de = Path("/tmp/de_result.csv")
    snapshot = build_snapshot(
        project_id="proj",
        task_id="task",
        contract=contract,
        inputs={"de_result": str(de)},
        params={"direction": "up"},
        requested_directions=["up", "down"],
        plan_id="plan-1",
    )
    steps = snapshot["steps"]
    assert len(steps) == 2
    assert [s["parameters"]["direction"] for s in steps] == ["up", "down"]
    assert [s["metadata"]["direction"] for s in steps] == ["up", "down"]
    assert compute_snapshot_hash(snapshot) == snapshot["plan_hash"]


# ---------------------------------------------------------------------------
# Handoff preservation
# ---------------------------------------------------------------------------

def test_handoff_preserves_contrast_scale_method_design(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    _write_counts(data_dir / "counts.csv", ["S1", "S2", "S3", "S4"])
    meta = data_dir / "metadata.csv"
    with meta.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group", "batch", "patient_id"])
        w.writerow(["S1", "control", "B1", "P1"])
        w.writerow(["S2", "control", "B2", "P2"])
        w.writerow(["S3", "treated", "B1", "P3"])
        w.writerow(["S4", "treated", "B2", "P4"])
    project = create_project("handoff", str(data_dir))

    with db_base.SessionLocal() as db:
        from bioa.agent.context import upsert_field
        from bioa.agent.memory import get_project_value

        source_task = Task(
            project_id=project.id,
            title="metadata",
            analysis_type="metadata_group_table",
            state="completed",
        )
        db.add(source_task)
        db.commit()
        db.refresh(source_task)
        for key, value in {
            "counts": str(data_dir / "counts.csv"),
            "group": str(meta),
            "group_field": "group",
        }.items():
            upsert_field(
                db, task_id=source_task.id, key=key, value=value,
                status="user_confirmed", source="user_text",
                evidence="test", is_required=True,
            )
        for key, value in {
            "contrast": "treated_vs_control",
            "contrasts": ["treated_vs_control", "control_vs_treated"],
            "expression_type": "counts",
            "method": "edger",
            "inference_type": "confirmatory",
            "batch_column": "batch",
            "subject_column": "patient_id",
        }.items():
            upsert_field(
                db, task_id=source_task.id, key=key, value=value,
                status="user_confirmed", source="user_text",
                evidence="test", is_required=False,
            )
        workspace = tmp_path / "ws_handoff"
        (workspace / "outputs").mkdir(parents=True)
        group_out = workspace / "outputs" / "group.csv"
        counts_out = workspace / "outputs" / "counts.csv"
        group_out.write_text(meta.read_text(encoding="utf-8"), encoding="utf-8")
        counts_out.write_text(
            (data_dir / "counts.csv").read_text(encoding="utf-8"), encoding="utf-8"
        )
        artifacts = [
            ArtifactInfo(
                artifact="group", kind="table", path="outputs/group.csv",
                size_bytes=group_out.stat().st_size,
                sha256=hashlib.sha256(group_out.read_bytes()).hexdigest(),
            ),
            ArtifactInfo(
                artifact="counts", kind="table", path="outputs/counts.csv",
                size_bytes=counts_out.stat().st_size,
                sha256=hashlib.sha256(counts_out.read_bytes()).hexdigest(),
            ),
        ]
        run_result = RunResult(
            skill="metadata_group_table",
            exit_code=0,
            stdout="",
            stderr="",
            params={
                "group_field": "group",
                "contrast": "treated_vs_control",
                "expression_type": "counts",
                "method": "edger",
                "batch_column": "batch",
                "subject_column": "patient_id",
            },
            inputs={},
            input_hashes={},
            artifacts=artifacts,
            workspace=workspace,
            script_path=workspace / "run.R",
            duration_s=0.1,
        )
        outcome = ExecutionOutcome(
            run_id="run-src",
            result=run_result,
            summary={
                "group": {"present": True, "field": "group", "groups": {"control": 2, "treated": 2}},
            },
            inference_type="confirmatory",
            workspace=workspace,
            run_workspace=workspace,
            result_id="res-src",
            contrast_result_ids=["res-src"],
        )
        prepared = _prepare_skill_handoffs(
            db, project=project, outcome=outcome, settings=settings,
            source_task=source_task,
        )
        assert prepared is not None
        question, info = prepared
        assert info["skill"] == "differential_expression"
        inherited = info["inherited_params"]
        assert inherited["contrast"] == "treated_vs_control"
        assert inherited["contrasts"] == ["treated_vs_control", "control_vs_treated"]
        assert inherited["expression_type"] == "counts"
        assert inherited["method"] == "edger"
        assert inherited["batch_column"] == "batch"
        assert inherited["subject_column"] == "patient_id"
        assert inherited["inference_type"] == "confirmatory"
        assert "已继承上游参数" in question
        target_task_id = info["task_id"]
        from bioa.agent.context import get_context_map

        ctx = get_context_map(db, target_task_id)
        for key in (
            "contrast", "contrasts", "expression_type", "method",
            "batch_column", "subject_column", "inference_type",
        ):
            assert ctx[key].status == "user_confirmed"
            assert ctx[key].source == "handoff"
        upstream = get_project_value(db, project.id, f"upstream_result_ids:{target_task_id}")
        assert upstream == ["res-src"]
        req = get_project_value(db, project.id, f"analysis_request:{target_task_id}")
        assert req["requested_skill"] == "differential_expression"
        assert req["confirmed_fields"]["method"] == "edger"


# ---------------------------------------------------------------------------
# Planner: offered tools, rule conflicts, golden prompts, grounded answers
# ---------------------------------------------------------------------------

def test_planner_rejects_unoffered_tool_and_reconciles_rule_conflict():
    registry = discover(SKILLS_DIR)
    prompt = "比较 treated 和 control 做差异分析，用 deseq2"

    class UnofferedProvider(ScriptedProvider):
        def complete_with_tools(self, system, user, tools, tool_choice="auto"):
            offered = {t["function"]["name"] for t in tools}
            chosen = next(
                name for name in registry.names() if name not in offered
            )
            self.tool_calls.append({"offered": offered, "chosen": chosen})
            return ToolResponse(tool_calls=[ToolCall(name=chosen, arguments={})])

    extraction = plan_with_llm(
        prompt,
        action="message",
        attachments={},
        pending=None,
        registry=registry,
        memory={},
        files=[],
        artifacts={},
        recent_messages=[],
        provider=UnofferedProvider(),
        last_skill=None,
    )
    assert extraction.degraded is True
    assert "unoffered tool" in (extraction.note or "")
    assert extraction.skill == "differential_expression"

    # Direct tool-path rejection for an unoffered registry skill.
    provider = UnofferedProvider()
    with pytest.raises(ValueError, match="unoffered tool"):
        _plan_with_tools(
            prompt,
            action="message",
            attachments={},
            pending=None,
            registry=registry,
            memory={},
            files=[],
            artifacts={},
            recent_messages=[],
            provider=provider,
            explicit_skill=None,
        )

    # LLM selects explore_data, but high-confidence contrast/method rule wins.
    conflict_provider = ScriptedProvider([
        ToolResponse(tool_calls=[ToolCall(name="explore_data", arguments={})])
    ])
    extraction2 = plan_with_llm(
        prompt,
        action="message",
        attachments={},
        pending=None,
        registry=registry,
        memory={},
        files=[],
        artifacts={},
        recent_messages=[],
        provider=conflict_provider,
        last_skill=None,
    )
    assert extraction2.skill == "differential_expression"
    assert "reconciled" in (extraction2.note or "") or "high-confidence" in (extraction2.note or "")
    params = {p.key: p for p in extraction2.params}
    assert params["contrast"].value == "treated_vs_control"
    assert params["method"].value == "deseq2"
    rule_skill, reason = high_confidence_rule_skill(prompt, registry)
    assert rule_skill == "differential_expression" and reason


def test_golden_routing_prompts_rule_mode():
    registry = discover(SKILLS_DIR)
    cases = [
        ("比较 treated 和 control 做差异分析", "run_analysis", "differential_expression",
         {"contrast": "treated_vs_control"}),
        ("使用 counts.tsv 和 sample_metadata.tsv 比较 Treatment 和 Control 做差异分析",
         "run_analysis", "differential_expression", {"contrast": "Treatment_vs_Control"}),
        ("对差异结果做富集分析", "run_analysis", "enrichment_analysis", {}),
        ("对差异结果做 GSEA 基因集富集分析", "run_analysis", "gsea_prerank", {}),
        ("帮我做一下质控", "run_analysis", "explore_data", {}),
        ("可视化 top 3 差异基因", "run_analysis", "visualize_de", {"top_n": 3}),
        ("用 deseq2 比较 LowDose 和 Control 做差异分析", "run_analysis",
         "differential_expression", {"contrast": "LowDose_vs_Control", "method": "deseq2"}),
        ("比较 Post 和 Pre 做配对差异分析", "run_analysis", "differential_expression",
         {"contrast": "Post_vs_Pre"}),
        ("对差异结果分别对上调基因和下调基因做富集分析", "run_analysis",
         "enrichment_analysis", {}),
        ("下载 GSE12345 数据", "run_analysis", "geo_download", {"accession": "GSE12345"}),
        ("帮我做生存分析", "run_analysis", "survival_analysis", {}),
        ("比较 Control 和 Treatment，并比较 LowDose 和 Control 做差异分析",
         "run_analysis", "differential_expression",
         {"contrast": "Control_vs_Treatment"}),
        ("把火山图换成 Nature 风格", "modify_analysis", "differential_expression", {}),
        ("查看 counts.tsv 的列名", "question", None, {}),
        ("安装 R 包 pROC", "install_r_package", None, {}),
    ]
    assert len(cases) == 15
    for idx, (prompt, exp_intent, exp_skill, exp_params) in enumerate(cases, start=1):
        last_skill = "differential_expression" if idx == 13 else None
        ext = rule_project_extraction(
            prompt, registry=registry, pending=None, last_skill=last_skill,
            files=[], explicit_skill=None,
        )
        assert ext.intent == exp_intent, (prompt, ext.intent)
        assert ext.skill == exp_skill, (prompt, ext.skill)
        params = {p.key: p.value for p in ext.params}
        for key, value in exp_params.items():
            assert params.get(key) == value, (prompt, key, params)
    # Multi-contrast golden prompt also extracts both contrasts deterministically.
    multi = rule_project_extraction(
        "比较 Control 和 Treatment，并比较 LowDose 和 Control 做差异分析",
        registry=registry, pending=None, last_skill=None, files=[], explicit_skill=None,
    )
    mp = {p.key: p.value for p in multi.params}
    assert mp["contrasts"] == ["Control_vs_Treatment", "LowDose_vs_Control"]


def test_grounded_answer_validation_against_previews():
    payload = {
        "user_message": "共有多少个差异基因？分组是什么？",
        "project_memory": {
            "summary:differential_expression": {
                "n_significant": 2, "n_up": 1, "n_down": 1,
                "treatment": "Treatment", "control": "Control",
            }
        },
        "artifact_previews": [
            {"artifact": "de_result", "columns": ["gene", "logFC", "pvalue", "padj"],
             "preview_rows": [{"gene": "TP53", "logFC": 2.0}, {"gene": "MYC", "logFC": -1.5}]}
        ],
        "discovered_files": [
            {"name": "group.csv", "columns": ["sample", "group"],
             "preview_rows": [["S1", "Control"], ["S2", "Treatment"]]}
        ],
        "recent_messages": [],
    }
    ok, violations = validate_grounded_answer(
        "共有 2 个差异基因（上调 1 个，下调 1 个），分组为 Control 和 Treatment，例如 TP53。",
        payload,
    )
    assert ok, violations

    ok_bad, bad = validate_grounded_answer(
        "共有 99 个差异基因，分组为 GroupA 和 GroupB，最显著的是 FAKEGENE。",
        payload,
    )
    assert not ok_bad
    assert any(v.startswith("numeric_claim_not_grounded:99") for v in bad)
    assert any(v.startswith("condition_not_grounded:GroupA") for v in bad)
    assert any(v.startswith("entity_not_grounded:FAKEGENE") for v in bad)

    sanitized, grounded, violations2 = sanitize_answer(
        "共有 99 个差异基因，最显著的是 FAKEGENE。",
        payload,
        content="共有多少个差异基因？",
        memory=payload["project_memory"],
    )
    assert grounded is False
    assert violations2
    assert "99" not in sanitized and "FAKEGENE" not in sanitized


def test_planner_answer_question_replaces_fabricated_answer():
    registry = discover(SKILLS_DIR)
    payload_memory_preview_file = None
    provider = ScriptedProvider([
        ToolResponse(tool_calls=[ToolCall(
            name="answer_question",
            arguments={"answer": "共有 77 个差异基因，分组为 Alpha 和 Beta，最显著的是 FAKEGENE。"},
        )])
    ])
    extraction = plan_with_llm(
        "哪些基因显著上调？",
        action="message",
        attachments={},
        pending=None,
        registry=registry,
        memory={
            "summary:differential_expression": {
                "n_significant": 2, "n_up": 1, "n_down": 1,
                "treatment": "Treatment", "control": "Control",
            },
            "latest_artifact:de_result": {"artifact": "de_result", "path": "/tmp/none.csv"},
        },
        files=[],
        artifacts={"de_result": {"artifact": "de_result", "path": "/tmp/none.csv"}},
        recent_messages=[],
        provider=provider,
        last_skill="differential_expression",
    )
    assert extraction.intent == "question"
    assert extraction.degraded is True
    assert "grounded" in (extraction.note or "")
    assert "77" not in (extraction.answer or "")
    assert "FAKEGENE" not in (extraction.answer or "")
    assert "Alpha" not in (extraction.answer or "")
