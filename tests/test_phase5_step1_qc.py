"""Phase 5 Step 1 regression tests: scale safety, metadata preservation, pre-exec QC gate."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from bioa.agent.dataset_flow import build_dataset_flow
from bioa.agent.project_chat import _infer_expression_type_from_matrix
from bioa.core.config import Settings
from bioa.execution.preflight import prepare_input_adaptation
from bioa.results import ArtifactStore
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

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


def _write_counts(path: Path, samples: list[str], n_genes: int = 12, *, ts: str = ",") -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter=ts)
        w.writerow(["gene", *samples])
        for i in range(1, n_genes + 1):
            w.writerow([f"g{i:02d}", *[str(120 + i * 5 + j * 3) for j in range(len(samples))]])


def _write_group(path: Path, rows: list[tuple[str, str]], *, header=("sample", "group"), ts: str = ",") -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter=ts)
        w.writerow(list(header))
        for row in rows:
            w.writerow(list(row))


def _write_tpm(path: Path, samples: list[str], n_genes: int = 12) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["gene_id", *samples])
        for i in range(1, n_genes + 1):
            w.writerow([f"g{i:02d}", *[f"{10.5 + i + j * 1.25:.4f}" for j in range(len(samples))]])


def test_expression_type_inference_is_delimiter_aware_for_tsv(tmp_path):
    tpm = tmp_path / "expression_tpm.tsv"
    _write_tpm(tpm, ["S1", "S2", "S3", "S4"])
    assert _infer_expression_type_from_matrix(tpm) == "tpm"

    fpkm = tmp_path / "expression_fpkm.tsv"
    fpkm.write_text("gene_id\tFPKM_01\tFPKM_02\ng1\t10.5\t20.2\ng2\t1.2\t3.4\n", encoding="utf-8")
    assert _infer_expression_type_from_matrix(fpkm) == "fpkm"

    counts = tmp_path / "counts.tsv"
    counts.write_text("gene_id\tS1\tS2\ng1\t10\t20\ng2\t5\t7\n", encoding="utf-8")
    assert _infer_expression_type_from_matrix(counts) == "counts"

    logm = tmp_path / "logm.tsv"
    logm.write_text("gene_id\tS1\tS2\ng1\t-1.2\t3.4\ng2\t2.2\t5.1\n", encoding="utf-8")
    assert _infer_expression_type_from_matrix(logm) == "logcpm"

    other = tmp_path / "other_values.tsv"
    other.write_text("gene_id\tS1\tS2\ng1\t120.5\t340.2\ng2\t80.1\t22.9\n", encoding="utf-8")
    assert _infer_expression_type_from_matrix(other) == "other"


def test_tsv_tpm_chat_proposal_is_safe_and_exploratory(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    _write_tpm(data_dir / "expression_tpm.tsv", ["S1", "S2", "S3", "S4", "S5", "S6"])
    _write_group(
        data_dir / "sample_metadata.tsv",
        [("S1", "control"), ("S2", "control"), ("S3", "control"),
         ("S4", "treated"), ("S5", "treated"), ("S6", "treated")],
    )
    project = create_project("tpm_safe", str(data_dir))
    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    p = turn.proposal
    assert p["params"]["expression_type"] == "tpm"
    assert p["params"]["inference_type"] == "exploratory"
    assert p["defaults"].get("expression_type") != "counts"
    assert p["defaults"].get("inference_type") != "confirmatory"
    assert any("非 counts" in w for w in p.get("warnings", []))
    assert any("exploratory" in w for w in p.get("warnings", []))


def test_tsv_tpm_with_explicit_deseq2_is_blocked_before_execution(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    _write_tpm(data_dir / "expression_tpm.tsv", ["S1", "S2", "S3", "S4", "S5", "S6"])
    _write_group(
        data_dir / "sample_metadata.tsv",
        [("S1", "control"), ("S2", "control"), ("S3", "control"),
         ("S4", "treated"), ("S5", "treated"), ("S6", "treated")],
    )
    project = create_project("tpm_block", str(data_dir))
    turn = send_message(
        project.id,
        content="用 deseq2 比较 treated 和 control 做差异分析",
        settings=settings,
    )
    assert turn.state == "interview", turn.assistant
    assert turn.proposal is None
    assert "limma" in turn.assistant and "原始 counts" in turn.assistant
    # Ensure no DE result was executed.
    results = list((tmp_path / "data" / "workspaces" / project.id).glob("results/res-*.json"))
    assert results == []


def test_metadata_extra_columns_preserved_and_dataset_spec_design_fields(tmp_path):
    registry = discover(SKILLS_DIR)
    contract = registry.get("differential_expression")
    counts = tmp_path / "counts.tsv"
    samples = ["S1", "S2", "S3", "S4"]
    _write_counts(counts, samples, ts="\t")
    group = tmp_path / "sample_metadata.tsv"
    with group.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["sample_id", "condition", "batch", "patient_id"])
        w.writerow(["S1", "control", "B1", "P1"])
        w.writerow(["S2", "control", "B2", "P2"])
        w.writerow(["S3", "treated", "B1", "P3"])
        w.writerow(["S4", "treated", "B2", "P4"])
    out = prepare_input_adaptation(
        contract, {"counts": counts, "group": group}, tmp_path / "normalized",
        params={"contrast": "treated_vs_control"},
    )
    assert out["status"] in ("adapted", "ok"), out.get("question")
    normalized_group = None
    for rec in out.get("records", []):
        if rec["input"] == "group":
            normalized_group = Path(rec["output"])
    assert normalized_group is not None and normalized_group.is_file()
    header = normalized_group.read_text(encoding="utf-8").splitlines()[0].split(",")
    assert {"sample", "group", "batch", "patient_id"} <= set(header)
    text = normalized_group.read_text(encoding="utf-8")
    assert "B1" in text and "P1" in text

    flow = build_dataset_flow(
        {"counts": counts, "group": normalized_group},
        contract=contract,
        param_values={"expression_type": "counts"},
        param_statuses={"expression_type": "user_confirmed"},
        adaptation_records=out.get("records") or [],
        allow_questions=False,
    )
    assert flow is not None
    design = flow.spec.experimental_design
    assert design.get("batch_column") == "batch"
    assert design.get("pairing_column") == "patient_id"
    assert {"sample", "group", "batch", "patient_id"} <= set(design.get("columns") or [])
    assert flow.spec.source_information.get("metadata_original_path")
    assert flow.spec.source_information.get("metadata_original_sha256")


def test_partial_sample_mismatch_blocks_before_execution(tmp_path):
    registry = discover(SKILLS_DIR)
    contract = registry.get("differential_expression")
    counts = tmp_path / "counts.csv"
    _write_counts(counts, ["S1", "S2", "S3", "S4"])
    group = tmp_path / "group.csv"
    _write_group(group, [("S1", "control"), ("S2", "control"), ("S3", "treated"), ("S9", "treated")])
    out = prepare_input_adaptation(
        contract, {"counts": counts, "group": group}, tmp_path / "normalized",
        params={"contrast": "treated_vs_control"},
    )
    assert out["status"] == "blocked"
    assert not out.get("records")
    q = out.get("question") or ""
    assert "S4" in q and "S9" in q
    assert "sample_name_mismatch" in q or "不完全一致" in q


def test_blocked_question_surfaces_adapt_issues_like_duplicate_genes(tmp_path):
    registry = discover(SKILLS_DIR)
    contract = registry.get("differential_expression")
    counts = tmp_path / "counts.tsv"
    counts.write_text(
        "gene_id\tS1\tS2\tS3\tS4\n"
        "g01\t10\t12\t11\t13\n"
        "g01\t5\t6\t7\t8\n"
        "g02\tNA\t9\t10\t11\n"
        "g03\t20\t21\t22\t23\n",
        encoding="utf-8",
    )
    group = tmp_path / "group.tsv"
    group.write_text("sample\tgroup\nS1\tcontrol\nS2\tcontrol\nS3\ttreated\nS4\ttreated\n", encoding="utf-8")
    out = prepare_input_adaptation(
        contract, {"counts": counts, "group": group}, tmp_path / "normalized",
        params={"contrast": "treated_vs_control"},
    )
    assert out["status"] == "blocked"
    q = out.get("question") or ""
    assert "重复基因" in q or "duplicate_gene" in q


def test_batch_confounded_design_blocks_in_pre_execution_qc(tmp_path):
    registry = discover(SKILLS_DIR)
    contract = registry.get("differential_expression")
    counts = tmp_path / "counts.tsv"
    samples = [f"S{i}" for i in range(1, 9)]
    _write_counts(counts, samples, n_genes=20, ts="\t")
    group = tmp_path / "sample_metadata.tsv"
    with group.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["sample_id", "condition", "batch"])
        for i, sid in enumerate(samples, start=1):
            cond = "control" if i <= 4 else "treated"
            batch = "Batch1" if i <= 4 else "Batch2"
            w.writerow([sid, cond, batch])
    out = prepare_input_adaptation(
        contract, {"counts": counts, "group": group}, tmp_path / "normalized",
        params={"contrast": "treated_vs_control"},
    )
    assert out["status"] == "blocked", out.get("status")
    q = out.get("question") or ""
    assert "batch_confounded" in q or "混杂" in q


def _make_dummy_de_skill(root: Path, *, invalid_fdr: bool = False, method_default: str = "limma") -> Path:
    d = root / "differential_expression"
    (d / "lib").mkdir(parents=True, exist_ok=True)
    (d / "skill.md").write_text(
        f"""---
name: differential_expression
version: 0.1.0
language: r
description: Dummy DE for Step 1 QC tests
triggers: [差异, differential, 比较, 对比]
entrypoint: {{file: lib/analysis.R, call: run_de}}
inputs:
  required: [counts, group]
  properties:
    counts: {{type: file, format: profile:counts_matrix}}
    group: {{type: file, format: profile:sample_group_table}}
params:
  required: [contrast]
  properties:
    contrast: {{type: string, pattern: '^.+_vs_.+$'}}
    method: {{type: string, enum: [auto, deseq2, edger, limma], default: {method_default}}}
    expression_type: {{type: string, enum: [counts, tpm, fpkm, logcpm, other], default: counts}}
    inference_type: {{type: string, enum: [confirmatory, exploratory], default: confirmatory}}
    padj_cutoff: {{type: number, default: 0.05}}
    lfc_cutoff: {{type: number, default: 1.0}}
outputs:
  - artifact: de_result
    kind: table
    path: outputs/DE_result.csv
    schema: {{columns: [gene, logFC, pvalue, padj]}}
  - artifact: de_summary
    kind: report
    path: outputs/de_summary.json
    schema: {{required_keys: [method, contrast]}}
environment: {{profile: bioa-transcriptomics, auto_create: true}}
dependencies: {{r_packages: []}}
validation: {{}}
---
# dummy
""",
        encoding="utf-8",
    )
    padj = "1.5" if invalid_fdr else "0.01"
    (d / "lib" / "analysis.R").write_text(
        f"""bioa_finalize_outputs <- function(output_dir, params, res) invisible(NULL)
run_de <- function(inputs, params, output_dir) {{
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  write.csv(data.frame(gene = c("g01", "g02", "g03"),
                       logFC = c(2, -2, 0.1),
                       pvalue = c(0.001, 0.002, 0.5),
                       padj = c({padj}, 0.02, 0.9)),
            file.path(output_dir, "DE_result.csv"), row.names = FALSE)
  expr <- params$expression_type; if (is.null(expr) || !nzchar(expr)) expr <- "counts"
  method <- params$method; if (is.null(method) || !nzchar(method) || method == "auto") method <- "{method_default}"
  summary <- list(method = method, requested_method = method) 
  summary$contrast <- params$contrast
  summary$expression_type <- expr
  summary$inference_type <- if (expr == "counts") "confirmatory" else "exploratory"
  summary$treatment <- "treated"; summary$control <- "control"
  summary$n_tested <- 3L; summary$n_significant <- 2L; summary$n_up <- 1L; summary$n_down <- 1L
  summary$warnings <- list(); summary$software <- list(r_version = "4")
  jsonlite::write_json(summary, file.path(output_dir, "de_summary.json"), auto_unbox = TRUE)
  list(ok = TRUE)
}}
""",
        encoding="utf-8",
    )
    return root


def _prepare_dummy_project(tmp_path: Path, *, invalid_fdr: bool = False):
    skills = _make_dummy_de_skill(tmp_path / "skills", invalid_fdr=invalid_fdr)
    settings = _settings(tmp_path, skills_dir=skills)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    _write_counts(data_dir / "counts.csv", ["S1", "S2", "S3", "S4"])
    _write_group(data_dir / "group.csv", [("S1", "control"), ("S2", "control"), ("S3", "treated"), ("S4", "treated")])
    return settings, data_dir, create_project("p", str(data_dir))


def test_chat_dataset_id_consistent_and_post_qc_failure_propagates(tmp_path):
    tmp2 = tmp_path / "qc"
    settings2, data_dir, project2 = _prepare_dummy_project(tmp2, invalid_fdr=True)
    turn = send_message(project2.id, content="比较 treated 和 control 做差异分析", settings=settings2)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.proposal is not None
    turn = send_message(project2.id, content="确认", settings=settings2)
    assert turn.state == "failed", turn.assistant
    assert "科学 QC" in turn.assistant or "INVALID" in turn.assistant
    store = ArtifactStore(tmp2 / "data" / "workspaces" / project2.id)
    results = store.list_results(skill_name="differential_expression")
    assert results
    loaded = store.load_result(results[-1]["result_id"])
    assert loaded.status == "INVALID_RESULT"


def test_chat_dataset_id_matches_proposal_and_result(tmp_path):
    settings, data_dir, project = _prepare_dummy_project(tmp_path, invalid_fdr=False)
    # dataset_flow persists task_dataset_id; confirm should reuse it in AnalysisResult.
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    spec_id = turn.proposal["dataset_spec_id"]
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    store = ArtifactStore(tmp_path / "data" / "workspaces" / project.id)
    results = store.list_results(skill_name="differential_expression")
    assert results
    loaded = store.load_result(results[-1]["result_id"])
    assert loaded.dataset_id == spec_id
    # Run-archived dataset_spec.json is the canonical spec with same dataset_id
    saves = list((tmp_path / "data" / "workspaces" / project.id).rglob("_runs/*/dataset_spec.json"))
    assert saves
    archived = json.loads(saves[-1].read_text(encoding="utf-8"))
    assert archived["dataset_id"] == spec_id


def test_service_pre_execution_safety_blocks_noncount_count_method_and_allows_explicit_override(tmp_path):
    import pytest
    from bioa.execution.runner import ExecutionError
    from bioa.execution.service import _enforce_pre_execution_safety

    contract = discover(SKILLS_DIR).get("differential_expression")
    counts = tmp_path / "expression_tpm.tsv"
    _write_tpm(counts, ["S1", "S2", "S3", "S4"])
    group = tmp_path / "group.tsv"
    group.write_text("sample\tgroup\nS1\tcontrol\nS2\tcontrol\nS3\ttreated\nS4\ttreated\n", encoding="utf-8")
    with pytest.raises(ExecutionError) as excinfo:
        _enforce_pre_execution_safety(
            contract, {"counts": counts, "group": group},
            {"contrast": "treated_vs_control", "method": "deseq2", "expression_type": "tpm"},
        )
    assert "执行前科学 QC 阻断" in str(excinfo.value)
    # Explicit exploratory override (user-confirmed via data interview) is permitted.
    _enforce_pre_execution_safety(
        contract, {"counts": counts, "group": group},
        {"contrast": "treated_vs_control", "method": "deseq2",
         "expression_type": "tpm", "inference_type": "exploratory"},
    )


def test_chat_qc_exception_is_observable_not_swallowed(tmp_path, monkeypatch):
    settings, data_dir, project = _prepare_dummy_project(tmp_path, invalid_fdr=False)
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated output qc failure")

    monkeypatch.setattr("bioa.validation.output_qc.run_output_qc", _boom)
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "failed", turn.assistant
    assert "QC 执行异常" in turn.assistant and "simulated output qc failure" in turn.assistant
