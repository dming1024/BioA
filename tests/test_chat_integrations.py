"""Conversation main-flow integration tests:

* DataInterviewer questions/answers inside ``handle_project_chat`` with
  DatasetSpec persistence in the proposal;
* Workflow planning, approval, multi-step execution, upstream artifact
  handoff, result lineage and checkpoint resume inside ``send_message``.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from bioa.core.config import Settings
from bioa.results import ArtifactStore
from bioa.services import create_project, init_runtime, project_view, send_message

ROOT = Path(__file__).resolve().parents[1]


def _write_skill(root: Path, name: str, frontmatter: str, r_code: str) -> None:
    d = root / name
    (d / "lib").mkdir(parents=True, exist_ok=True)
    (d / "skill.md").write_text(
        f"---\nname: {name}\nversion: 0.1.0\nlanguage: r\n{frontmatter.strip()}\n---\n\n# {name}\n",
        encoding="utf-8",
    )
    (d / "lib" / "analysis.R").write_text(r_code, encoding="utf-8")


def _make_dummy_skills(tmp_path: Path, *, gsea_fail_marker: Path | None = None) -> Path:
    skills = tmp_path / "skills"
    _write_skill(
        skills,
        "differential_expression",
        """description: Dummy DE for chat integration tests
triggers: [差异, 火山图, differential, deg, 比较]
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
    method: {type: string, enum: [auto, deseq2, edger, limma], default: auto}
    expression_type: {type: string, enum: [counts, tpm, fpkm, logcpm, other], default: counts}
    inference_type: {type: string, enum: [confirmatory, exploratory], default: confirmatory}
    padj_cutoff: {type: number, default: 0.05}
    lfc_cutoff: {type: number, default: 1.0}
outputs:
  - artifact: de_result
    kind: table
    path: outputs/DE_result.csv
    schema: {columns: [gene, logFC, pvalue, padj], types: {gene: string, logFC: number, pvalue: number, padj: number}}
  - artifact: de_summary
    kind: report
    path: outputs/de_summary.json
    schema: {required_keys: [method, contrast, expression_type, inference_type, treatment, control, n_tested, n_significant, n_up, n_down]}
environment: {profile: bioa-transcriptomics, auto_create: true}
dependencies: {r_packages: []}
validation: {}""",
        """bioa_finalize_outputs <- function(output_dir, params, res) invisible(NULL)
run_de <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  write.csv(data.frame(gene = c("g01", "g02", "g03"),
                       logFC = c(2, -2, 0.1),
                       pvalue = c(0.001, 0.002, 0.5),
                       padj = c(0.01, 0.02, 0.9)),
            file.path(output_dir, "DE_result.csv"), row.names = FALSE)
  expr <- params$expression_type; if (is.null(expr) || !nzchar(expr)) expr <- "counts"
  method <- params$method
  if (is.null(method) || !nzchar(method) || method == "auto") method <- "limma"
  inf <- if (expr == "counts") params$inference_type else "exploratory"
  if (is.null(inf) || !nzchar(inf)) inf <- "confirmatory"
  summary <- list(method = method, requested_method = method,
                  contrast = params$contrast, expression_type = expr,
                  inference_type = inf, treatment = "treated", control = "control",
                  requested_inference_type = inf, padj_cutoff = 0.05, lfc_cutoff = 1.0,
                  n_tested = 3L, n_significant = 2L, n_up = 1L, n_down = 1L,
                  warnings = list(), software = list(r_version = "4"))
  jsonlite::write_json(summary, file.path(output_dir, "de_summary.json"), auto_unbox = TRUE)
  list(ok = TRUE)
}
""",
    )
    _write_skill(
        skills,
        "explore_data",
        """description: Dummy exploration
triggers: [质控, 探索, qc]
entrypoint: {file: lib/analysis.R, call: run_explore}
inputs:
  required: [counts]
  properties:
    counts: {type: file, format: profile:counts_matrix}
params:
  required: []
  properties:
outputs:
  - artifact: qc_summary
    kind: report
    path: outputs/qc_summary.json
    schema: {required_keys: [n_samples, n_genes]}
environment: {profile: bioa-base, auto_create: true}
dependencies: {r_packages: []}
validation: {}""",
        """bioa_finalize_outputs <- function(output_dir, params, res) invisible(NULL)
run_explore <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  jsonlite::write_json(list(n_samples = 4L, n_genes = 3L, ok = TRUE),
                       file.path(output_dir, "qc_summary.json"), auto_unbox = TRUE)
  list(ok = TRUE)
}
""",
    )
    _write_skill(
        skills,
        "enrichment_analysis",
        """description: Dummy enrichment
triggers: [富集, enrichment, ora]
entrypoint: {file: lib/analysis.R, call: run_enrich}
inputs:
  required: [de_result]
  properties:
    de_result: {type: file, format: profile:de_result_table}
params:
  required: []
  properties:
    direction: {type: string, enum: [all, up, down], default: all}
outputs:
  - artifact: enrichment_result
    kind: table
    path: outputs/enrichment.csv
    schema: {columns: [term, pvalue, padj], types: {term: string, pvalue: number, padj: number}}
environment: {profile: bioa-transcriptomics, auto_create: true}
dependencies: {r_packages: []}
validation: {}""",
        """bioa_finalize_outputs <- function(output_dir, params, res) invisible(NULL)
run_enrich <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  write.csv(data.frame(term = c("PathwayA"), pvalue = c(0.001), padj = c(0.01)),
            file.path(output_dir, "enrichment.csv"), row.names = FALSE)
  list(ok = TRUE)
}
""",
    )
    marker_clause = ""
    if gsea_fail_marker is not None:
        marker_r = json.dumps(str(gsea_fail_marker))
        marker_clause = (
            f'  if (!file.exists({marker_r})) stop("simulated gsea failure")\n'
        )
    _write_skill(
        skills,
        "gsea_prerank",
        """description: Dummy GSEA
triggers: [gsea, 基因集]
entrypoint: {file: lib/analysis.R, call: run_gsea}
inputs:
  required: [de_result]
  properties:
    de_result: {type: file, format: profile:de_result_table}
params:
  required: []
  properties: {}
outputs:
  - artifact: gsea_result
    kind: table
    path: outputs/gsea.csv
    schema: {columns: [term, NES, pvalue]}
environment: {profile: bioa-transcriptomics, auto_create: true}
dependencies: {r_packages: []}
validation: {}""",
        """bioa_finalize_outputs <- function(output_dir, params, res) invisible(NULL)
run_gsea <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
""" + marker_clause + """  write.csv(data.frame(term = c("PathwayA"), NES = c(1.8), pvalue = c(0.01)),
            file.path(output_dir, "gsea.csv"), row.names = FALSE)
  list(ok = TRUE)
}
""",
    )
    _write_skill(
        skills,
        "visualize_de",
        """description: Dummy visualization
triggers: [可视化, 火山图]
entrypoint: {file: lib/analysis.R, call: run_plot}
inputs:
  required: [de_result]
  properties:
    de_result: {type: file, format: profile:de_result_table}
params:
  required: []
  properties: {}
outputs:
  - artifact: volcano
    kind: figure
    path: outputs/volcano.svg
environment: {profile: bioa-base, auto_create: true}
dependencies: {r_packages: []}
validation: {}""",
        """bioa_finalize_outputs <- function(output_dir, params, res) invisible(NULL)
run_plot <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  writeLines('<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>',
             file.path(output_dir, "volcano.svg"))
  list(ok = TRUE)
}
""",
    )
    return skills


def _settings(tmp_path: Path, skills_dir: Path) -> Settings:
    return Settings(
        env="test",
        allowed_data_roots=str(tmp_path),
        data_dir=str(tmp_path / "data"),
        skills_dir=str(skills_dir),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def _write_data(data_dir: Path, *, small: bool = False) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    samples = ["S1", "S2", "S3", "S4"]
    with (data_dir / "counts.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 7):
            if small:
                vals = [10 + i + j for j in range(4)]  # integers, max < 50 -> ambiguous scale
            else:
                vals = [100 + i * 10 + j for j in range(4)]
            w.writerow([f"g{i:02d}", *vals])
    with (data_dir / "group.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in samples:
            w.writerow([s, "treated" if s in ("S3", "S4") else "control"])


# ---------------------------------------------------------------------------
# DataInterviewer in conversation main flow
# ---------------------------------------------------------------------------
def test_chat_data_interviewer_asks_scale_and_persists_dataset_spec(tmp_path):
    skills = _make_dummy_skills(tmp_path)
    settings = _settings(tmp_path, skills)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    _write_data(data_dir, small=True)
    project = create_project("di_scale", str(data_dir))

    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析",
        settings=settings,
    )
    # Ambiguous integer scale -> DataInterviewer asks before showing a proposal.
    assert turn.state == "interview", turn.assistant
    assert turn.proposal is None
    assert "counts" in turn.assistant and "TPM" in turn.assistant
    assert turn.question and "尺度" in turn.question

    # DatasetSpec is persisted and registered in project memory.
    view = project_view(project.id, settings)
    spec_keys = [k for k in view["context"]["context"].keys()] if isinstance(view["context"], dict) else []
    # project_view context payload structure may differ; inspect assistant message payloads instead
    assert turn.task_id

    turn = send_message(project.id, content="TPM", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.proposal is not None
    assert turn.proposal["params"]["expression_type"] == "tpm"
    spec = turn.proposal["dataset_spec"]
    assert spec["expression_scale"] == "tpm"
    assert spec["fields"]["expression_scale"]["status"] == "user_confirmed"
    assert spec["fields"]["expression_scale"]["source"] == "data_interview"
    assert spec["fields"]["experimental_design"]["status"] == "user_provided"
    assert set(spec["experimental_design"]["groups"]) == {"treated", "control"}
    assert spec["dataset_id"].startswith("ds-")
    assert "dataset_spec" in turn.assistant
    saved = Path(turn.proposal["dataset_spec"]["source_information"]["saved_path"])
    assert saved.is_file()
    assert json.loads(saved.read_text(encoding="utf-8"))["expression_scale"] == "tpm"

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution["summary"]["expression_type"] == "tpm"
    assert turn.execution["summary"]["inference_type"] == "exploratory"


def test_chat_data_interviewer_method_compatibility_gate(tmp_path):
    skills = _make_dummy_skills(tmp_path)
    settings = _settings(tmp_path, skills)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    _write_data(data_dir, small=False)
    project = create_project("di_method", str(data_dir))

    turn = send_message(
        project.id,
        content="用 deseq2 比较 treated 和 control 做差异分析，表达类型是 tpm",
        settings=settings,
    )
    assert turn.state == "interview", turn.assistant
    assert "limma" in turn.assistant and "deseq2" in turn.assistant.lower()

    turn = send_message(project.id, content="改用 limma", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.proposal["params"]["expression_type"] == "tpm"
    assert turn.proposal["params"]["method"] == "limma"

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution["summary"]["method"] == "limma"
    assert turn.execution["summary"]["inference_type"] == "exploratory"


# ---------------------------------------------------------------------------
# Workflow in conversation main flow
# ---------------------------------------------------------------------------
def test_chat_workflow_plan_confirm_execute_and_lineage(tmp_path):
    skills = _make_dummy_skills(tmp_path)
    settings = _settings(tmp_path, skills)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    _write_data(data_dir)
    project = create_project("wf_full", str(data_dir))

    turn = send_message(
        project.id,
        content="运行完整 bulk RNAseq 流程，比较 treated 和 control 做差异分析",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "workflow_bulk_rnaseq"
    proposal = turn.proposal
    assert proposal["workflow"]["template"] == "bulk_rnaseq"
    step_ids = [s["step_id"] for s in proposal["workflow"]["steps"]]
    assert step_ids == ["explore", "de", "enrichment", "gsea", "visualize"]
    assert "BioA Workflow Plan" in turn.assistant
    assert "differential_expression" in turn.assistant
    assert proposal["params"]["contrast"] == "treated_vs_control"

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    assert turn.skill == "workflow_bulk_rnaseq"
    results = {r["step_id"]: r for r in turn.execution["results"]}
    assert all(r["status"] == "succeeded" for r in results.values())
    assert results["de"]["summary"]["n_significant"] == 2
    names = {a["artifact"] for a in turn.artifacts}
    assert {"qc_summary", "de_result", "enrichment_result", "gsea_result", "volcano"} <= names

    # Per-step AnalysisResults stored with upstream lineage
    store = ArtifactStore(tmp_path / "data" / "workspaces" / project.id)
    de_res = store.load_result(results["de"]["result_id"])
    enr_res = store.load_result(results["enrichment"]["result_id"])
    gsea_res = store.load_result(results["gsea"]["result_id"])
    assert de_res.skill_name == "differential_expression"
    assert de_res.result_id in enr_res.upstream_result_ids
    assert de_res.result_id in gsea_res.upstream_result_ids
    assert enr_res.upstream_result_ids == [results["de"]["result_id"]]

    # Workflow checkpoint/report persisted
    wf_id = turn.execution["workflow_id"]
    checkpoint = tmp_path / "data" / "workspaces" / project.id / "workflows" / f"{wf_id}.json"
    assert checkpoint.is_file()
    assert json.loads(checkpoint.read_text(encoding="utf-8"))["status"] == "succeeded"

    # Memory records downstream latest artifacts/summaries
    turn2 = send_message(project.id, content="刚才的差异结果有多少显著基因？", settings=settings)
    assert "2" in turn2.assistant


def test_chat_workflow_partial_failure_and_resume(tmp_path):
    marker = tmp_path / "gsea_marker"
    skills = _make_dummy_skills(tmp_path, gsea_fail_marker=marker)
    settings = _settings(tmp_path, skills)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    _write_data(data_dir)
    project = create_project("wf_resume", str(data_dir))

    turn = send_message(
        project.id,
        content="运行完整 bulk RNAseq 流程，比较 treated 和 control 做差异分析",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "failed", turn.assistant
    assert turn.execution_ok is False
    results = {r["step_id"]: r for r in turn.execution["results"]}
    assert results["explore"]["status"] == "succeeded"
    assert results["de"]["status"] == "succeeded"
    assert results["enrichment"]["status"] == "succeeded"
    assert results["gsea"]["status"] == "failed"
    assert results["visualize"]["status"] == "succeeded"  # depends only on de, not gsea
    de_result_id_before = results["de"]["result_id"]
    assert "继续工作流" in turn.assistant

    # Fix the failing step and resume from checkpoint without re-running DE.
    marker.write_text("ok", encoding="utf-8")
    turn = send_message(project.id, content="继续工作流", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    results2 = {r["step_id"]: r for r in turn.execution["results"]}
    assert results2["de"]["result_id"] == de_result_id_before  # not re-run
    assert results2["gsea"]["status"] == "succeeded"
    names = {a["artifact"] for a in turn.artifacts}
    assert "gsea_result" in names


def test_chat_workflow_cancel_pending_proposal(tmp_path):
    skills = _make_dummy_skills(tmp_path)
    settings = _settings(tmp_path, skills)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    _write_data(data_dir)
    project = create_project("wf_cancel", str(data_dir))
    turn = send_message(
        project.id,
        content="运行完整 bulk RNAseq 流程，比较 treated 和 control 做差异分析",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval"
    turn = send_message(project.id, content="取消", settings=settings)
    assert turn.state == "cancelled"
    assert turn.intent == "cancel"
