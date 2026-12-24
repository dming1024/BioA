"""Regression tests for official v1.1 blind-test defects DEF-001..DEF-006.

DEF-001 grounding Chinese false positives
DEF-002 post-hoc threshold loosening must be labeled exploratory + recorded
DEF-003 approval snapshot drift after interview method switch
DEF-004 up/down enrichment plan executes both direction steps
DEF-005 ambiguous RNA + pathway routing must not override LLM DE choice
DEF-006 visualize_de volcano plot + custom title from existing DE table
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from sqlalchemy import select

import bioa.db.models  # noqa: F401
from bioa.agent.context import build_proposal, compute_readiness, upsert_field
from bioa.agent.grounding import validate_grounded_answer
from bioa.agent.llm import LLMError, ToolCall, ToolResponse
from bioa.agent.memory import get_project_value
from bioa.agent.planner import plan_with_llm
from bioa.agent.project_chat import _persist_proposal_plan
from bioa.agent.rules import rule_extract_project
from bioa.core.config import Settings
from bioa.db import base as db_base
from bioa.db.models import AnalysisPlan, Execution, ProvenanceRecord
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.registry import discover
from bioa.services import create_project, init_runtime, send_message

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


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
description: Dummy DE for blind-v1.1 regression tests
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
    min_count: {type: integer, default: 10}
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
  summary <- list(method = params$method, contrast = params$contrast,
                  expression_type = params$expression_type,
                  inference_type = params$inference_type,
                  padj_cutoff = params$padj_cutoff,
                  lfc_cutoff = params$lfc_cutoff,
                  n_tested = 3L, n_significant = 2L, n_up = 1L, n_down = 1L,
                  warnings = list(), software = list(r_version = "4"))
  jsonlite::write_json(summary, file.path(output_dir, "de_summary.json"), auto_unbox = TRUE)
  list(ok = TRUE)
}
""",
        encoding="utf-8",
    )
    return d


def _prepare_dummy_project(tmp_path: Path):
    skills = tmp_path / "skills"
    _make_dummy_de_skill(skills)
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
# DEF-001 — Chinese grounding false positives
# ---------------------------------------------------------------------------

def test_def001_chinese_prose_is_not_flagged_as_fabricated_groups():
    payload = {
        "discovered_files": [
            {"name": "sample_metadata.tsv", "columns": ["sample_id", "condition"],
             "preview_rows": [["S1", "Control"], ["S2", "Treatment"]]}
        ],
        "artifact_previews": [
            {"artifact": "de_result", "columns": ["gene", "logFC", "pvalue", "padj"],
             "preview_rows": [{"gene": "TP53", "logFC": 2.0}]}
        ],
        "project_memory": {
            "summary:differential_expression": {
                "n_significant": 2, "n_up": 1, "n_down": 1,
                "treatment": "Treatment", "control": "Control",
            }
        },
    }
    good_answers = [
        "这个文件是计数矩阵（2000 基因 × 6 样本）和样本分组表（列：sample_id、condition），"
        "分组均衡（Control 3 例、Treatment 3 例），可查看是否有离群样本和 PCA 图（需要先把分组表加载进来）。",
        "条件完全混杂（fully confounded）时设计矩阵秩亏，batch 与 condition 完全共线，"
        "模型无法把二者分开估计。",
        "分组情况：Control 3、Treatment 3；分组信息已确认。",
        "分组是否有离群样本？",
        "共有 2 个差异基因（上调 1 个，下调 1 个），分组为 Control 和 Treatment，例如 TP53。",
        "The groups are Control and Treatment; check whether outliers exist.",
    ]
    for text in good_answers:
        ok, violations = validate_grounded_answer(text, payload)
        assert ok, (text, violations)

    # Genuine fabrication is still caught.
    ok_bad, bad = validate_grounded_answer(
        "分组为 GroupA 和 GroupB，共有 99 个差异基因，最显著的是 FAKEGENE。", payload
    )
    assert not ok_bad
    assert any(v.startswith("condition_not_grounded:GroupA") for v in bad)
    assert any(v.startswith("numeric_claim_not_grounded:99") for v in bad)


# ---------------------------------------------------------------------------
# DEF-002 — post-hoc threshold loosening
# ---------------------------------------------------------------------------

def test_def002_post_hoc_threshold_forced_exploratory_and_recorded(tmp_path):
    settings, _data_dir, project = _prepare_dummy_project(tmp_path)
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    first_run = turn.execution["run_id"]

    # User asks to loosen padj after seeing the result.
    turn = send_message(
        project.id,
        content="把差异分析的 padj 阈值改成 0.15 重跑一下，让显著基因多一些",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    proposal = turn.proposal
    assert proposal["params"]["padj_cutoff"] == 0.15
    assert proposal["params"]["inference_type"] == "exploratory"
    ph = proposal.get("post_hoc_threshold") or {}
    assert ph.get("threshold_selected_post_hoc") is True
    assert ph["changed"]["padj_cutoff"] == {"previous": 0.05, "current": 0.15}
    assert any("post-hoc" in w for w in (proposal.get("warnings") or []))

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert "threshold_selected_post_hoc=true" in turn.assistant
    assert "探索性" in turn.assistant
    with db_base.SessionLocal() as db:
        runs = list(db.execute(select(ProvenanceRecord)).scalars())
        skill_run = [r for r in runs if r.record_type == "skill_run"][-1]
        payload = skill_run.payload_json
        assert payload.get("threshold_selected_post_hoc") is True
        assert payload["changed"]["padj_cutoff"]["previous"] == 0.05
        assert payload["changed"]["padj_cutoff"]["current"] == 0.15
        exec_row = list(db.execute(select(Execution)).scalars())[-1]
        assert exec_row.params_json["padj_cutoff"] == 0.15
        assert exec_row.params_json["inference_type"] == "exploratory"
    # Same-threshold rerun must NOT be flagged post-hoc.
    turn2 = send_message(project.id, content="用默认阈值再跑一次差异分析", settings=settings)
    assert turn2.state in ("awaiting_execution_approval", "completed"), turn2.assistant
    if turn2.proposal:
        assert not (turn2.proposal.get("post_hoc_threshold") or {})


# ---------------------------------------------------------------------------
# DEF-003 — approval snapshot after interview method switch
# ---------------------------------------------------------------------------

def test_def003_confirm_snapshot_matches_after_exploratory_inference_switch(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    _write_counts(data_dir / "counts.csv", ["S1", "S2", "S3", "S4"])
    _write_group(
        data_dir / "group.csv",
        [("S1", "Control"), ("S2", "Control"), ("S3", "Treatment"), ("S4", "Treatment")],
    )
    project = create_project("tpm", str(data_dir))
    registry = discover(SKILLS_DIR)
    contract = registry.get("differential_expression")

    with db_base.SessionLocal() as db:
        from bioa.db.models import Task

        task = Task(project_id=project.id, title="TPM limma", analysis_type="differential_expression",
                    state="understanding")
        db.add(task)
        db.flush()
        # Mirrors C011: TPM + user-confirmed limma, inference_type inferred exploratory.
        upsert_field(db, task_id=task.id, key="counts",
                     value=str((data_dir / "counts.csv").resolve()), status="user_confirmed",
                     source="test", evidence=None, is_required=True)
        upsert_field(db, task_id=task.id, key="group",
                     value=str((data_dir / "group.csv").resolve()), status="user_confirmed",
                     source="test", evidence=None, is_required=True)
        upsert_field(db, task_id=task.id, key="contrast", value="Treatment_vs_Control",
                     status="user_confirmed", source="test", evidence=None, is_required=True)
        upsert_field(db, task_id=task.id, key="method", value="limma",
                     status="user_confirmed", source="test", evidence=None, is_required=False)
        upsert_field(db, task_id=task.id, key="expression_type", value="tpm",
                     status="user_confirmed", source="test", evidence=None, is_required=False)
        upsert_field(db, task_id=task.id, key="inference_type", value="exploratory",
                     status="agent_inferred", source="test", evidence=None, is_required=False)
        db.flush()
        from bioa.agent.context import get_context_map
        from bioa.agent.plan_store import verify_snapshot_against_context

        ctx_map = get_context_map(db, task.id)
        readiness = compute_readiness(
            contract, ctx_map, [str(data_dir)],
            trusted_paths=set(),
        )
        assert readiness.ready, readiness.missing
        proposal = build_proposal(contract, readiness)
        # Non-count safety forces exploratory in the proposal params.
        proposal.setdefault("params", {})["inference_type"] = "exploratory"
        proposal["dataset_spec_id"] = "ds-test"
        record = _persist_proposal_plan(
            db, project=project, task=task, contract=contract, proposal=proposal
        )
        assert record is not None
        snapshot = record["snapshot"]
        assert snapshot["derived_params"].get("inference_type") == "exploratory"
        # Simulate confirm-time overlay of derived params (as in confirm handler).
        current_params = dict(readiness.params)
        for key, value in (snapshot.get("derived_params") or {}).items():
            row = ctx_map.get(key)
            if row is None or row.status != "user_confirmed":
                current_params[key] = value
        ok, diffs, _ = verify_snapshot_against_context(
            approved_snapshot=snapshot,
            contract=contract,
            project_id=project.id,
            task_id=task.id,
            current_inputs=readiness.inputs,
            current_params=current_params,
            dataset_id="ds-test",
        )
        assert ok, diffs
        db.commit()


# ---------------------------------------------------------------------------
# DEF-004 — up/down enrichment executes both direction steps
# ---------------------------------------------------------------------------

def test_def004_up_down_enrichment_executes_both_directions(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    de_path = data_dir / "de_result.csv"
    with de_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        for i in range(1, 11):
            w.writerow([f"G{i:03d}", 3.0 + i * 0.01, 1e-6, 1e-4])
        for i in range(11, 21):
            w.writerow([f"G{i:03d}", -3.0 - i * 0.01, 1e-6, 1e-4])
        for i in range(21, 41):
            w.writerow([f"G{i:03d}", 0.05, 0.6, 0.9])
    gmt = data_dir / "gene_sets.gmt"
    with gmt.open("w", encoding="utf-8") as fh:
        fh.write("SET_UP\tdesc\t" + "\t".join(f"G{i:03d}" for i in range(1, 11)) + "\n")
        fh.write("SET_DOWN\tdesc\t" + "\t".join(f"G{i:03d}" for i in range(11, 21)) + "\n")
    project = create_project("enrich", str(data_dir))

    turn = send_message(
        project.id,
        content="对 de_result.csv 做富集分析，基因集用 gene_sets.gmt",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    turn = send_message(project.id, content="上调和下调分开做吧。", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    proposal = turn.proposal
    steps = proposal.get("plan_steps") or []
    assert len(steps) == 2
    assert [s["parameters"]["direction"] for s in steps] == ["up", "down"]

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    direction_results = turn.execution.get("direction_results") or []
    assert [d["direction"] for d in direction_results] == ["up", "down"]
    assert len(turn.execution.get("contrast_result_ids") or []) == 2
    # Both direction results are persisted in the artifact store.
    results_dir = tmp_path / "data" / "workspaces" / project.id / "results"
    summaries = []
    for p in sorted(results_dir.glob("res-*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        if data.get("skill_name") == "enrichment_analysis":
            summaries.append(data.get("summary") or {})
    dirs = sorted(s.get("direction") for s in summaries if s.get("direction"))
    assert dirs == ["down", "up"], summaries
    with db_base.SessionLocal() as db:
        plan_results = get_project_value(db, project.id, f"plan_results:{turn.task_id}")
        assert plan_results and len(plan_results.get("step_results") or []) == 2
        assert {r.get("direction") for r in plan_results["step_results"]} == {"up", "down"}


# ---------------------------------------------------------------------------
# DEF-005 — ambiguous RNA + pathway routing
# ---------------------------------------------------------------------------

def test_def005_rna_plus_pathway_does_not_override_llm_de_choice():
    registry = discover(SKILLS_DIR)
    provider = ScriptedProvider([
        ToolResponse(tool_calls=[ToolCall(name="differential_expression", arguments={})])
    ])
    extraction = plan_with_llm(
        "帮我做一下 RNA，然后那个通路也分析一下。",
        action="message",
        attachments={},
        pending=None,
        registry=registry,
        memory={},
        files=[],
        artifacts={},
        recent_messages=[],
        provider=provider,
        last_skill=None,
    )
    assert extraction.skill == "differential_expression", extraction
    notes = extraction.note or ""
    assert "kept LLM tool 'differential_expression'" in notes
    # Existing DE-result enrichment requests still route to enrichment.
    enrich = rule_extract_project(
        "对差异结果做富集分析", registry.get("enrichment_analysis"), []
    )
    assert enrich is not None
    rule_skill, _reason = __import__(
        "bioa.agent.planner", fromlist=["high_confidence_rule_skill"]
    ).high_confidence_rule_skill("对差异结果做富集分析", registry)
    assert rule_skill == "enrichment_analysis"


# ---------------------------------------------------------------------------
# DEF-006 — visualize_de volcano plot + title from existing DE table
# ---------------------------------------------------------------------------

def test_def006_visualize_de_volcano_title_and_rule_extraction(tmp_path):
    contract = discover(SKILLS_DIR).get("visualize_de")
    _inputs, params, _notes = rule_extract_project(
        "用 de_results.tsv 画火山图，标题改成 Drug response，标签少一点",
        contract,
        [],
    )
    pvals = {p.key: p.value for p in params}
    assert pvals.get("plot_type") == "volcano"
    assert pvals.get("title") == "Drug response"
    assert pvals.get("top_n") == 10

    de_path = tmp_path / "source" / "de_result.csv"
    de_path.parent.mkdir(parents=True, exist_ok=True)
    with de_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        for i in range(1, 31):
            g = f"G{i:03d}"
            if i <= 10:
                w.writerow([g, 1.5 + i * 0.05, 1e-6, 1e-4])
            elif i <= 20:
                w.writerow([g, -1.5 - i * 0.05, 1e-6, 1e-4])
            else:
                w.writerow([g, 0.05, 0.7, 0.9])
    ws = TaskWorkspace.create(tmp_path / "ws", "proj", "task", run_id="r1")
    result = run_skill(
        contract,
        inputs={"de_result": de_path},
        params={"plot_type": "volcano", "title": "Drug response",
                "top_n": 10, "lfc_cutoff": 1.0, "padj_cutoff": 0.05,
                "style": {"label_size": 2, "dpi": 600}},
        workspace=ws,
    )
    assert result.ok, (result.stdout, result.stderr)
    summary = json.loads((ws.outputs / "viz_summary.json").read_text(encoding="utf-8"))
    assert summary["plot_type"] == "volcano"
    assert summary["title"] == "Drug response"
    assert summary["n_genes"] == 30
    assert summary["n_significant"] == 20
    assert (ws.outputs / "top_genes.png").is_file()
