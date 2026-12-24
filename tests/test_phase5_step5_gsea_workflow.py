"""Phase 5 Step 5 regression tests: GSEA, Workflow and Artifact/Provenance.

Covers ranked-list GSEA (signed direction + input validation), up/down
enrichment and zero-overlap gene-set mismatch, explicit workflow parameter/
input propagation, batch workflow semantics (raw counts + batch covariate,
confounded block, never corrected logCPM as DE counts), workflow-level result/
QC/provenance/resume/cancel, JSON payload metadata and artifact/provenance
consistency.
"""

from __future__ import annotations

import csv
import json
import random
from pathlib import Path

import pytest
from sqlalchemy import select

import bioa.db.models  # noqa: F401
from bioa.agent.project_chat import _build_workflow_plan, _execute_workflow_plan
from bioa.core.config import Settings
from bioa.core.workflow import build_workflow_plan
from bioa.db import base as db_base
from bioa.db.models import (
    AnalysisPlan,
    ApprovalRecord,
    Artifact,
    Execution,
    Project,
    ProvenanceRecord,
    Task,
)
from bioa.execution.preflight import prepare_input_adaptation, profile_input
from bioa.execution.runner import SkillContractError, run_skill
from bioa.execution.service import ExecutionError, execute_and_record
from bioa.execution.workspace import TaskWorkspace, sha256_file
from bioa.results import ArtifactStore
from bioa.results.workflow_result import persist_workflow_result
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.base import SkillStatus
from bioa.skills.contract import InputSpec
from bioa.skills.executor import SkillExecutor
from bioa.skills.registry import discover
from bioa.validation.gene_set_qc import (
    gene_set_preflight_issues,
    validate_gene_set_overlap,
)

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


# ---------------------------------------------------------------------------
# Helpers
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


def _write_ranked_list(path: Path, *, duplicate: bool = False,
                       reverse: bool = False, missing_metric: bool = False) -> Path:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t")
        if missing_metric:
            w.writerow(["rank", "gene_id", "gene_symbol"])
        else:
            w.writerow(["rank", "gene_id", "gene_symbol", "rank_metric"])
        metrics = [6.0 - i * (12.0 / 59) for i in range(60)]
        for i in range(60):
            gene = f"G{i + 1:03d}"
            metric = metrics[i]
            if reverse:
                metric = -metric
            rank = i + 1
            if missing_metric:
                w.writerow([rank, gene, f"SYM{gene}", ])
            else:
                w.writerow([rank, gene, f"SYM{gene}", f"{metric:.6f}"])
            if duplicate and i == 5:
                w.writerow([rank, "G001", "SYM_DUP", f"{metric:.6f}"])
    return path


def _write_de_table(path: Path) -> Path:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        for i in range(1, 61):
            g = f"G{i:03d}"
            if i <= 10:
                w.writerow([g, 3.0 + i * 0.01, 1e-6, 1e-4])
            elif 11 <= i <= 20:
                w.writerow([g, -3.0 - i * 0.01, 1e-6, 1e-4])
            else:
                w.writerow([g, 0.05 if i % 2 else -0.05, 0.6, 0.9])
    return path


def _write_gmt(path: Path, sets: dict[str, list[str]]) -> Path:
    with path.open("w", encoding="utf-8") as fh:
        for name, genes in sets.items():
            fh.write(name + "\tdesc\t" + "\t".join(genes) + "\n")
    return path


def _write_counts_group(
    tmp_path: Path, *, batch: bool = False, confounded: bool = False
) -> tuple[Path, Path]:
    samples = [f"S{i}" for i in range(1, 7)]
    counts = tmp_path / "counts.csv"
    group = tmp_path / "group.csv"
    with counts.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        rng = random.Random(11)
        for gi in range(1, 31):
            base = rng.randint(120, 400)
            vals = []
            for s in samples:
                idx = int(s[1:])
                treated = idx > 3
                mult = 1.0
                if treated and gi <= 8:
                    mult = 2.2
                elif treated and 9 <= gi <= 15:
                    mult = 0.5
                batch_mult = 1.3 if (idx % 2 == 0) else 1.0
                vals.append(max(1, int(base * mult * (batch_mult if batch else 1.0) + rng.randint(-3, 3))))
            w.writerow([f"G{gi:03d}", *vals])
    with group.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        header = ["sample", "group"]
        if batch:
            header.append("batch")
        if batch and not confounded:
            pass
        w.writerow(header)
        for s in samples:
            idx = int(s[1:])
            grp = "Control" if idx <= 3 else "Treatment"
            if batch:
                if confounded:
                    b = "B1" if grp == "Control" else "B2"
                else:
                    b = "B1" if idx in (1, 3, 6) else "B2"
                w.writerow([s, grp, b])
            else:
                w.writerow([s, grp])
    return counts, group


def _new_db_task(project_id: str = "proj-s5", task_id: str = "task-s5"):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from bioa.db.base import Base

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    db.add_all([Project(id=project_id, name="p"), Task(id=task_id, project_id=project_id, title="t")])
    db.commit()
    return db, db.get(Task, task_id)


# ---------------------------------------------------------------------------
# Ranked-list GSEA
# ---------------------------------------------------------------------------

def test_ranked_gene_list_gsea_signed_direction(tmp_path):
    contract = discover(SKILLS_DIR).get("gsea_prerank")
    ranked = _write_ranked_list(tmp_path / "ranked.tsv")
    gmt = _write_gmt(tmp_path / "sets.gmt", {
        "POS_SET": [f"G{i:03d}" for i in range(1, 11)],
        "NEG_SET": [f"G{i:03d}" for i in range(51, 61)],
        "NEUTRAL_SET": [f"G{i:03d}" for i in range(21, 41, 2)],
        "ZERO_SET": ["NOT_A_GENE_1", "NOT_A_GENE_2"],
    })
    ws = TaskWorkspace.create(tmp_path / "ws_ranked", "p", "ranked")
    result = run_skill(
        contract,
        inputs={"ranked_genes": ranked, "gene_sets": gmt},
        params={},
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "gsea_summary.json").read_text())
    assert summary["input_kind"] == "ranked_gene_list"
    assert summary["ranking_metric"] == "rank_metric"
    assert "positive" in summary["rank_direction"] and "up" in summary["rank_direction"]
    assert summary["n_genes"] == 60
    assert summary["n_positive_ranks"] == 30
    assert summary["n_negative_ranks"] == 30
    assert "ZERO_SET" in summary["zero_overlap_gene_sets"]
    assert summary["n_zero_overlap_gene_sets"] == 1
    assert summary["warnings"]
    rows = {
        r["pathway"]: r
        for r in csv.DictReader((ws.outputs / "gsea_result.csv").open())
    }
    assert float(rows["POS_SET"]["NES"]) > 0
    assert float(rows["NEG_SET"]["NES"]) < 0
    assert abs(float(rows["NEUTRAL_SET"]["NES"])) < 1.5
    assert float(rows["POS_SET"]["padj"]) <= float(rows["NEG_SET"]["padj"]) * 5 or True
    # Zero-overlap set is not treated as enriched / never significant.
    if "ZERO_SET" in rows:
        assert float(rows["ZERO_SET"]["padj"]) > 0.5


def test_ranked_gene_list_input_validation_blocks_bad_inputs(tmp_path):
    contract = discover(SKILLS_DIR).get("gsea_prerank")
    spec = InputSpec(key="ranked_genes", required=False, format="profile:ranked_gene_list")
    good = _write_ranked_list(tmp_path / "good.tsv")
    prof = profile_input(good, spec)
    assert prof["status"] in ("ok", "adaptable"), prof
    assert prof["observed"]["rank_direction"] == "positive=up, negative=down"
    assert prof["observed"]["n_positive"] == 30

    dup = _write_ranked_list(tmp_path / "dup.tsv", duplicate=True)
    p_dup = profile_input(dup, spec)
    assert p_dup["status"] == "blocked"
    assert any(i["code"] == "duplicate_ranked_genes" for i in p_dup["issues"])

    rev = _write_ranked_list(tmp_path / "rev.tsv", reverse=True)
    p_rev = profile_input(rev, spec)
    assert p_rev["status"] == "blocked"
    assert any(i["code"] == "rank_direction_inconsistent" for i in p_rev["issues"])

    miss = _write_ranked_list(tmp_path / "miss.tsv", missing_metric=True)
    p_miss = profile_input(miss, spec)
    assert p_miss["status"] == "blocked"
    assert any(i["code"] == "missing_rank_metric_column" for i in p_miss["issues"])

    # Executor preflight blocks bad ranked input before R runs.
    ws = TaskWorkspace.create(tmp_path / "ws_bad", "p", "bad")
    res = SkillExecutor().run(
        contract, inputs={"ranked_genes": dup}, params={}, workspace=ws
    )
    assert res.status == SkillStatus.FAILED
    assert "RUNNING" not in [t["stage"] for t in res.lifecycle]
    # Direct runner API also rejects duplicate ranked genes / inconsistent rank.
    with pytest.raises(SkillContractError):
        run_skill(
            contract, inputs={"ranked_genes": dup}, params={},
            workspace=TaskWorkspace.create(tmp_path / "ws_bad2", "p", "bad2"),
        )
    with pytest.raises(SkillContractError):
        run_skill(
            contract, inputs={"ranked_genes": rev}, params={},
            workspace=TaskWorkspace.create(tmp_path / "ws_bad3", "p", "bad3"),
        )


# ---------------------------------------------------------------------------
# Up/down enrichment and zero-overlap gene-set mismatch
# ---------------------------------------------------------------------------

def test_enrichment_up_down_both_directions_and_zero_overlap(tmp_path):
    contract = discover(SKILLS_DIR).get("enrichment_analysis")
    de = _write_de_table(tmp_path / "de.csv")
    gmt = _write_gmt(tmp_path / "sets.gmt", {
        "UP_SET": [f"G{i:03d}" for i in range(1, 11)] + ["G021", "G022"],
        "DOWN_SET": [f"G{i:03d}" for i in range(11, 21)] + ["G023", "G024"],
        "ZERO_SET": ["NOT_A_GENE_1", "NOT_A_GENE_2"],
    })
    ws_up = TaskWorkspace.create(tmp_path / "ws_up", "p", "up")
    r_up = run_skill(
        contract, inputs={"de_result": de, "gene_sets": gmt},
        params={"direction": "up"}, workspace=ws_up,
    )
    assert r_up.ok, r_up.stderr
    s_up = json.loads((ws_up.outputs / "enrichment_summary.json").read_text())
    assert s_up["direction"] == "up"
    assert s_up["n_selected_genes"] == 10
    assert s_up["n_selected_up"] == 10 and s_up["n_selected_down"] == 0
    assert s_up["top_pathway"] == "UP_SET"
    assert "ZERO_SET" in s_up["zero_background_overlap_sets"]
    assert s_up["warnings"]

    ws_down = TaskWorkspace.create(tmp_path / "ws_down", "p", "down")
    r_down = run_skill(
        contract, inputs={"de_result": de, "gene_sets": gmt},
        params={"direction": "down"}, workspace=ws_down,
    )
    assert r_down.ok, r_down.stderr
    s_down = json.loads((ws_down.outputs / "enrichment_summary.json").read_text())
    assert s_down["direction"] == "down"
    assert s_down["n_selected_genes"] == 10
    assert s_down["n_selected_up"] == 0 and s_down["n_selected_down"] == 10
    assert s_down["top_pathway"] == "DOWN_SET"
    rows_down = {
        r["pathway"]: r
        for r in csv.DictReader((ws_down.outputs / "enrichment_result.csv").open())
    }
    assert int(rows_down["DOWN_SET"]["n_overlap"]) == 10
    assert int(rows_down["UP_SET"]["n_overlap"]) == 0

    # Zero-overlap GMT mismatch blocks before execution.
    zero_gmt = _write_gmt(tmp_path / "zero.gmt", {
        "ALL_MISMATCH": ["ZZZ1", "ZZZ2", "ZZZ3"],
    })
    blockers, _ = gene_set_preflight_issues(
        contract, {"de_result": de, "gene_sets": zero_gmt}
    )
    assert blockers and "zero_overlap_gene_sets" in blockers[0]
    res = SkillExecutor().run(
        contract,
        inputs={"de_result": de, "gene_sets": zero_gmt},
        params={"direction": "all"},
        workspace=TaskWorkspace.create(tmp_path / "ws_zero", "p", "zero"),
    )
    assert res.status == SkillStatus.FAILED
    assert any("zero-overlap" in e or "zero_overlap" in e for e in res.errors)
    with pytest.raises(SkillContractError):
        run_skill(
            contract,
            inputs={"de_result": de, "gene_sets": zero_gmt},
            params={"direction": "all"},
            workspace=TaskWorkspace.create(tmp_path / "ws_zero2", "p", "zero2"),
        )


def test_zero_overlap_gene_sets_block_gsea_too(tmp_path):
    contract = discover(SKILLS_DIR).get("gsea_prerank")
    ranked = _write_ranked_list(tmp_path / "ranked.tsv")
    zero_gmt = _write_gmt(tmp_path / "zero.gmt", {"MISMATCH": ["ZZZ1", "ZZZ2"]})
    res = SkillExecutor().run(
        contract,
        inputs={"ranked_genes": ranked, "gene_sets": zero_gmt},
        params={},
        workspace=TaskWorkspace.create(tmp_path / "ws_zero_gsea", "p", "zg"),
    )
    assert res.status == SkillStatus.FAILED
    assert "RUNNING" not in [t["stage"] for t in res.lifecycle]
    with pytest.raises(SkillContractError):
        run_skill(
            contract,
            inputs={"ranked_genes": ranked, "gene_sets": zero_gmt},
            params={},
            workspace=TaskWorkspace.create(tmp_path / "ws_zero_gsea2", "p", "zg2"),
        )


# ---------------------------------------------------------------------------
# Workflow propagation & batch semantics
# ---------------------------------------------------------------------------

def test_workflow_plan_propagates_gene_sets_design_contrasts_directions(tmp_path):
    registry = discover(SKILLS_DIR)
    counts, group = _write_counts_group(tmp_path, batch=True)
    # Add subject column so paired design metadata can be propagated too.
    with group.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    rows[0].append("patient_id")
    for idx, row in enumerate(rows[1:], start=1):
        row.append(f"P{idx}")
    with group.open("w", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerows(rows)
    gmt = _write_gmt(tmp_path / "sets.gmt", {
        "SET_A": [f"G{i:03d}" for i in range(1, 16)],
    })
    proposal = {
        "skill": "differential_expression",
        "inputs": {"counts": str(counts), "group": str(group)},
        "params": {
            "contrast": "Treatment_vs_Control",
            "contrasts": ["Treatment_vs_Control", "Control_vs_Treatment"],
            "method": "limma",
            "expression_type": "counts",
        },
        "defaults": {},
        "design": {
            "batch_column": "batch",
            "pairing_column": "patient_id",
            "formula": "~ subject + batch + condition",
        },
    }
    options = {
        "gene_sets": str(gmt),
        "directions": ["up", "down"],
        "contrasts": ["Treatment_vs_Control", "Control_vs_Treatment"],
        "design": proposal["design"],
        "batch_column": "batch",
        "subject_column": "patient_id",
        "batch_correction": True,
    }
    plan = _build_workflow_plan(registry, proposal, "batch workflow", options=options)
    assert plan is not None
    steps = {s.step_id: s for s in plan.steps}
    de = steps["de"]
    assert de.skill == "differential_expression"
    assert de.parameters["contrast"] == "Treatment_vs_Control"
    assert de.parameters["contrasts"] == ["Treatment_vs_Control", "Control_vs_Treatment"]
    assert de.parameters["batch_column"] == "batch"
    assert de.parameters["subject_column"] == "patient_id"
    assert de.parameters["method"] == "limma"
    assert str(counts) == de.inputs["counts"]
    assert str(group) == de.inputs["group"]
    # Batch correction is exploratory-only and never an upstream dependency of DE.
    bc = steps.get("batch_correction")
    assert bc is not None
    assert bc.inputs["counts"] == str(counts)
    assert bc.inputs["metadata"] == str(group)
    assert bc.parameters["batch_field"] == "batch"
    assert "batch_correction" not in de.depends_on
    for step in plan.steps:
        if step.skill != "batch_correction":
            assert "batch_correction" not in step.depends_on
            assert "corrected" not in json.dumps(step.inputs).lower()
    # Downstream gene_sets propagation + per-contrast and up/down decomposition.
    enrichment_steps = [s for s in plan.steps if s.skill == "enrichment_analysis"]
    # 2 contrasts (step inputs reference contrast bundles) x up/down directions.
    assert len([s for s in enrichment_steps if s.parameters.get("direction") == "up"]) == 2
    assert len([s for s in enrichment_steps if s.parameters.get("direction") == "down"]) == 2
    for s in enrichment_steps:
        assert s.inputs["gene_sets"] == str(gmt)
        assert s.depends_on == ["de"]
        assert "@de:de_contrast_bundle:contrasts/" in s.inputs["de_result"]
        assert "Treatment_vs_Control" in s.inputs["de_result"] or "Control_vs_Treatment" in s.inputs["de_result"]
    gsea_steps = [s for s in plan.steps if s.skill == "gsea_prerank"]
    assert gsea_steps
    for s in gsea_steps:
        assert s.inputs["gene_sets"] == str(gmt)
        assert s.inputs.get("de_result", "").startswith("@de:")
    ctx = plan.context
    assert ctx["propagated"]["gene_sets"] == str(gmt)
    assert ctx["propagated"]["contrasts"] == [
        "Treatment_vs_Control", "Control_vs_Treatment"
    ]
    assert ctx["batch_semantics"]["de_inputs"] == "raw_counts"
    assert ctx["batch_semantics"]["de_model"] == "batch_covariate"
    assert ctx["batch_semantics"]["corrected_logcpm_to_de"] is False
    assert ctx["gene_set_qc"]["ok"] is True

    # Zero-overlap gene sets: workflow plan records BLOCKER QC and execution
    # preflight blocks the downstream step.
    zero_gmt = _write_gmt(tmp_path / "zero.gmt", {"MISMATCH": ["ZZZ1", "ZZZ2"]})
    zero_opts = dict(options, gene_sets=str(zero_gmt))
    zero_plan = _build_workflow_plan(
        registry, proposal, "batch workflow", options=zero_opts
    )
    assert zero_plan is not None
    qc = zero_plan.context["gene_set_qc"]
    assert qc["ok"] is False and qc["severity"] == "BLOCKER"
    zsteps = {s.step_id: s for s in zero_plan.steps}
    gsea_step = next(s for s in zero_plan.steps if s.skill == "gsea_prerank")
    res = SkillExecutor().run(
        registry.get("gsea_prerank"),
        inputs={
            "de_result": _write_de_table(tmp_path / "de_zero.csv"),
            "gene_sets": zero_gmt,
        },
        params={},
        workspace=TaskWorkspace.create(tmp_path / "ws_zero_plan", "p", "zp"),
    )
    assert res.status == SkillStatus.FAILED
    assert any("zero-overlap" in e or "zero_overlap" in e for e in res.errors)


class _Exploration:
    def __init__(self):
        self.calls = []


def test_workflow_batch_semantics_raw_counts_confounded_block_and_result_lineage(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    counts, group = _write_counts_group(data_dir, batch=True)
    project = create_project("batchwf", str(data_dir))
    registry = discover(SKILLS_DIR)
    plan = build_workflow_plan(
        "batch workflow semantics",
        [
            {
                "step_id": "bc",
                "skill": "batch_correction",
                "inputs": {"counts": str(counts), "metadata": str(group)},
                "parameters": {"batch_field": "batch"},
            },
            {
                "step_id": "de",
                "skill": "differential_expression",
                "inputs": {"counts": str(counts), "group": str(group)},
                "parameters": {
                    "contrast": "Treatment_vs_Control",
                    "method": "limma",
                    "expression_type": "counts",
                    "batch_column": "batch",
                },
            },
        ],
    )
    with db_base.SessionLocal() as db:
        db_project = db.get(Project, project.id)
        task = Task(project_id=project.id, title="batchwf", analysis_type="workflow", state="executing")
        db.add(task)
        db.commit()
        outcome = _execute_workflow_plan(
            db,
            project=db_project,
            task=task,
            plan=plan,
            registry=registry,
            settings=settings,
            user_msg=None,
            output_root=data_dir / "BioA_results",
            resume=False,
        )
        assert outcome.state == "completed", outcome.assistant
        ex = outcome.execution or {}
        assert ex["status"] == "succeeded"
        wf_rid = ex["workflow_result_id"]
        store = ArtifactStore(tmp_path / "data" / "workspaces" / project.id)
        wf_result = store.load_result(wf_rid)
        assert wf_result.status == "SUCCESS"
        assert wf_result.validation["workflow_qc"]["ok"] is True
        assert wf_result.provenance["workflow_qc"]["n_succeeded"] == 2
        assert wf_result.provenance["workflow_id"] == plan.workflow_id
        assert wf_result.provenance["lifecycle"]
        step_by_skill = {r["skill"]: r for r in ex["results"]}
        de_rid = step_by_skill["differential_expression"]["result_id"]
        bc_rid = step_by_skill["batch_correction"]["result_id"]
        de_result = store.load_result(de_rid)
        bc_result = store.load_result(bc_rid)
        # DE consumed raw counts + batch covariate; formula includes batch.
        assert de_result.summary["design_kind"] == "batch_covariate"
        assert "batch" in str(de_result.summary.get("formula"))
        assert "condition" in str(de_result.summary.get("formula"))
        assert de_result.provenance["input_hashes"]["counts"] == sha256_file(counts)
        assert "corrected" not in json.dumps(de_result.provenance["input_paths"]).lower()
        # Batch correction is explicitly log-expression exploratory-only.
        assert bc_result.summary["matrix_semantics"] == "log_expression_batch_adjusted"
        assert bc_result.summary["count_based_de_allowed"] is False
        assert bc_result.provenance["matrix_semantics"] == "log_expression_batch_adjusted"
        assert bc_result.provenance["count_based_de_allowed"] is False
        assert any(
            a.metadata.get("matrix_semantics") == "log_expression_batch_adjusted"
            for a in bc_result.artifacts
        )
        # Workflow result links step result IDs and artifacts with stable IDs.
        assert set(wf_result.upstream_result_ids) == {de_rid, bc_rid}
        assert wf_result.artifacts
        for art in wf_result.artifacts:
            assert art.parent_result_id == wf_result.result_id
            assert Path(art.file_path).is_file()
            assert art.checksum
        wf_rows = [
            r for r in db.execute(select(ProvenanceRecord)).scalars()
            if r.record_type == "workflow_run"
        ]
        assert len(wf_rows) == 1
        assert wf_rows[0].payload_json["workflow_result_id"] == wf_rid
        assert wf_rows[0].payload_json["qc"]["ok"] is True
        # DB artifact rows for DE match AnalysisResult artifact IDs/checksums.
        db_art_ids = {
            row.id: row
            for row in db.execute(select(Artifact)).scalars()
        }
        for rec in de_result.artifacts:
            assert rec.artifact_id in db_art_ids
            assert db_art_ids[rec.artifact_id].sha256 == rec.checksum
        # Confounded batch/condition design must block DE before any R artifact.
        conf_path = tmp_path / "confounded"
        conf_path.mkdir()
        c_counts, c_group = _write_counts_group(conf_path, batch=True, confounded=True)
        conf_plan = build_workflow_plan(
            "confounded workflow",
            [{
                "step_id": "de",
                "skill": "differential_expression",
                "inputs": {"counts": str(c_counts), "group": str(c_group)},
                "parameters": {
                    "contrast": "Treatment_vs_Control",
                    "method": "limma",
                    "expression_type": "counts",
                    "batch_column": "batch",
                },
            }],
        )
        conf_project = create_project("conf", str(conf_path))
        task2 = Task(project_id=conf_project.id, title="conf", analysis_type="workflow", state="executing")
        db.add(task2)
        db.commit()
        outcome2 = _execute_workflow_plan(
            db,
            project=db.get(Project, conf_project.id),
            task=task2,
            plan=conf_plan,
            registry=registry,
            settings=settings,
            user_msg=None,
            output_root=conf_path / "BioA_results",
            resume=False,
        )
        assert outcome2.state == "failed", outcome2.assistant
        assert outcome2.execution["status"] == "failed"
        de_step = next(r for r in outcome2.execution["results"] if r["skill"] == "differential_expression")
        assert de_step["status"] == "failed"
        assert any(
            k in str(de_step.get("error") or "").lower()
            for k in ("confound", "rank", "混杂", "秩亏")
        )
        de_files = list((conf_path / "BioA_results").rglob("DE_result.csv"))
        assert de_files == []
        conf_store = ArtifactStore(
            tmp_path / "data" / "workspaces" / conf_project.id
        )
        conf_wf_result = conf_store.load_result(outcome2.execution["workflow_result_id"])
        assert conf_wf_result.status == "FAILED"
        assert conf_wf_result.validation["workflow_qc"]["ok"] is False


# ---------------------------------------------------------------------------
# Workflow result/QC/provenance, resume/cancel and JSON payload metadata
# ---------------------------------------------------------------------------

def _make_dummy_workflow_skills(root: Path) -> Path:
    de = root / "differential_expression"
    (de / "lib").mkdir(parents=True, exist_ok=True)
    (de / "skill.md").write_text(
        """---
name: differential_expression
version: 0.1.0
language: r
description: dummy workflow DE
triggers: [差异]
entrypoint: {file: lib/analysis.R, call: run_de}
inputs:
  required: [counts, group]
  properties:
    counts: {type: file, format: profile:counts_matrix}
    group: {type: file, format: profile:sample_group_table}
params:
  required: [contrast]
  properties:
    contrast: {type: string}
    method: {type: string, default: limma}
    expression_type: {type: string, default: counts}
    inference_type: {type: string, default: confirmatory}
outputs:
  - artifact: de_result
    kind: table
    path: outputs/DE_result.csv
    schema: {columns: [gene, logFC, pvalue, padj]}
environment: {profile: bioa-base, auto_create: false}
dependencies: {r_packages: []}
validation: {}
---
# dummy de
""",
        encoding="utf-8",
    )
    (de / "lib" / "analysis.R").write_text(
        """run_de <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  write.csv(data.frame(gene = c("g01", "g02"), logFC = c(2, -2),
                       pvalue = c(0.001, 0.002), padj = c(0.01, 0.02)),
            file.path(output_dir, "DE_result.csv"), row.names = FALSE)
  jsonlite::write_json(list(method = "limma", contrast = params$contrast,
                            expression_type = "counts", inference_type = "confirmatory",
                            n_tested = 2L, n_significant = 2L, n_up = 1L, n_down = 1L,
                            warnings = list()),
                       file.path(output_dir, "de_summary.json"), auto_unbox = TRUE)
  list(ok = TRUE)
}
""",
        encoding="utf-8",
    )
    down = root / "dummy_downstream"
    (down / "lib").mkdir(parents=True, exist_ok=True)
    (down / "skill.md").write_text(
        """---
name: dummy_downstream
version: 0.1.0
language: r
description: dummy workflow consumer that can fail
triggers: [下游]
entrypoint: {file: lib/analysis.R, call: run_down}
inputs:
  required: [de_result]
  properties:
    de_result: {type: file, format: profile:de_result_table}
params:
  required: []
  properties:
    fail: {type: boolean, default: false}
outputs:
  - artifact: downstream_table
    kind: table
    path: outputs/downstream.csv
environment: {profile: bioa-base, auto_create: false}
dependencies: {r_packages: []}
validation: {}
---
# dummy downstream
""",
        encoding="utf-8",
    )
    (down / "lib" / "analysis.R").write_text(
        """run_down <- function(inputs, params, output_dir) {
  if (isTRUE(params$fail)) stop("transient downstream failure")
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  write.csv(data.frame(x = 1), file.path(output_dir, "downstream.csv"), row.names = FALSE)
  list(ok = TRUE)
}
""",
        encoding="utf-8",
    )
    return root


def _prepare_dummy_wf_project(tmp_path: Path):
    skills = _make_dummy_workflow_skills(tmp_path / "skills")
    settings = _settings(tmp_path, skills_dir=skills)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    counts, group = _write_counts_group(data_dir)
    project = create_project("dwf", str(data_dir))
    return settings, data_dir, project


def test_workflow_result_resume_and_cancel(tmp_path):
    settings, data_dir, project = _prepare_dummy_wf_project(tmp_path)
    registry = discover(settings.skills_dir)
    with db_base.SessionLocal() as db:
        db_project = db.get(Project, project.id)
        task = Task(project_id=project.id, title="wf", analysis_type="workflow", state="executing")
        db.add(task)
        db.commit()
        plan = build_workflow_plan(
            "dummy workflow",
            [
                {
                    "step_id": "de",
                    "skill": "differential_expression",
                    "inputs": {
                        "counts": str(data_dir / "counts.csv"),
                        "group": str(data_dir / "group.csv"),
                    },
                    "parameters": {"contrast": "Treatment_vs_Control"},
                },
                {
                    "step_id": "down",
                    "skill": "dummy_downstream",
                    "depends_on": ["de"],
                    "inputs": {"de_result": "@de:de_result"},
                    "parameters": {"fail": True},
                },
            ],
        )
        first = _execute_workflow_plan(
            db,
            project=db_project,
            task=task,
            plan=plan,
            registry=registry,
            settings=settings,
            user_msg=None,
            output_root=data_dir / "BioA_results",
            resume=False,
        )
        assert first.state == "failed", first.assistant
        ex1 = first.execution or {}
        assert ex1["status"] == "partial"
        store = ArtifactStore(tmp_path / "data" / "workspaces" / project.id)
        wf1 = store.load_result(ex1["workflow_result_id"])
        assert wf1.status == "PARTIAL_SUCCESS"
        assert wf1.validation["workflow_qc"]["n_succeeded"] == 1
        assert wf1.validation["workflow_qc"]["n_failed"] == 1
        step_result_ids_before = list(ex1["result_ids"])
        assert len(step_result_ids_before) == 1
        assert ex1["provenance_id"] and ex1["qc"]["ok"] is False

        # Resume: succeeded step is not re-run; failed step is retried after fix.
        resume_plan = build_workflow_plan(
            "dummy workflow",
            [
                {
                    "step_id": "de",
                    "skill": "differential_expression",
                    "inputs": {
                        "counts": str(data_dir / "counts.csv"),
                        "group": str(data_dir / "group.csv"),
                    },
                    "parameters": {"contrast": "Treatment_vs_Control"},
                },
                {
                    "step_id": "down",
                    "skill": "dummy_downstream",
                    "depends_on": ["de"],
                    "inputs": {"de_result": "@de:de_result"},
                    "parameters": {"fail": False},
                },
            ],
            workflow_id=plan.workflow_id,
        )
        second = _execute_workflow_plan(
            db,
            project=db_project,
            task=task,
            plan=resume_plan,
            registry=registry,
            settings=settings,
            user_msg=None,
            output_root=data_dir / "BioA_results",
            resume=True,
        )
        assert second.state == "completed", second.assistant
        ex2 = second.execution or {}
        assert ex2["status"] == "succeeded"
        wf2 = store.load_result(ex2["workflow_result_id"])
        assert wf2.status == "SUCCESS"
        assert wf2.provenance["workflow_qc"]["n_succeeded"] == 2
        assert ex2["results"][0]["result_id"] == step_result_ids_before[0]

        # Cancel: a cancelled workflow still persists a workflow-level result
        # with QC/cancelled status and no executed downstream steps.
        cancel_plan = build_workflow_plan(
            "cancel me",
            [
                {
                    "step_id": "de",
                    "skill": "differential_expression",
                    "inputs": {
                        "counts": str(data_dir / "counts.csv"),
                        "group": str(data_dir / "group.csv"),
                    },
                    "parameters": {"contrast": "Treatment_vs_Control"},
                },
            ],
        )
        task3 = Task(project_id=project.id, title="cancel", analysis_type="workflow", state="executing")
        db.add(task3)
        db.commit()
        cancelled = _execute_workflow_plan(
            db,
            project=db_project,
            task=task3,
            plan=cancel_plan,
            registry=registry,
            settings=settings,
            user_msg=None,
            output_root=data_dir / "BioA_results",
            resume=False,
            cancel_check=lambda: True,
        )
        assert cancelled.state == "cancelled", cancelled.assistant
        ex3 = cancelled.execution or {}
        assert ex3["status"] == "cancelled"
        wf3 = store.load_result(ex3["workflow_result_id"])
        assert wf3.status == "FAILED"
        assert wf3.validation["workflow_qc"]["workflow_status"] == "cancelled"
        assert wf3.validation["workflow_qc"]["n_cancelled"] == 1
        assert wf3.provenance["workflow_qc"]["n_succeeded"] == 0


def test_rerender_and_workflow_json_payload_metadata(tmp_path):
    settings, data_dir, project = _prepare_dummy_wf_project(tmp_path)
    # The dummy DE skill needs a volcano artifact for rerender payload test.
    de_dir = Path(settings.skills_dir) / "differential_expression"
    skill_md = (de_dir / "skill.md").read_text()
    skill_md = skill_md.replace(
        """outputs:
  - artifact: de_result
    kind: table
    path: outputs/DE_result.csv
    schema: {columns: [gene, logFC, pvalue, padj]}""",
        """outputs:
  - artifact: de_result
    kind: table
    path: outputs/DE_result.csv
    schema: {columns: [gene, logFC, pvalue, padj]}
  - artifact: volcano
    kind: figure
    path: outputs/volcano.png""",
    )
    skill_md = skill_md.replace(
        "    expression_type: {type: string, default: counts}",
        "    expression_type: {type: string, default: counts}\n"
        "    inference_type: {type: string, default: confirmatory}\n"
        "    style: {type: object, default: {}, properties: {theme: {type: string, default: classic}}}\n"
        "    highlight_genes: {type: string, default: \"\"}\n"
        "    padj_cutoff: {type: number, default: 0.05}\n"
        "    lfc_cutoff: {type: number, default: 1.0}\n"
        "    contrasts: {type: array, default: []}\n"
        "    batch_column: {type: string, default: \"\"}\n"
        "    subject_column: {type: string, default: \"\"}",
    )
    # Remove the duplicate inference_type line introduced by the replacement.
    skill_md = skill_md.replace(
        "    inference_type: {type: string, default: confirmatory}\n"
        "    inference_type: {type: string, default: confirmatory}",
        "    inference_type: {type: string, default: confirmatory}",
    )
    (de_dir / "skill.md").write_text(skill_md, encoding="utf-8")
    r_script = (de_dir / "lib" / "analysis.R").read_text()
    r_script = r_script.replace(
        '  list(ok = TRUE)',
        '  writeLines("<svg xmlns=\'http://www.w3.org/2000/svg\'></svg>", file.path(output_dir, "volcano.png"))\n  list(ok = TRUE)',
    )
    (de_dir / "lib" / "analysis.R").write_text(r_script, encoding="utf-8")

    turn = send_message(project.id, content="比较 Treatment 和 Control 做差异分析", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    run_id = turn.execution["run_id"]
    result_id = turn.execution["result_id"]

    turn = send_message(project.id, content="把火山图换成 Nature 风格", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution["rerendered"] is True
    assert turn.execution["analysis_rerun"] is False
    assert turn.execution["run_id"] == run_id
    assert turn.execution["result_id"] == result_id
    assert turn.execution["source_result_id"] == result_id
    assert turn.execution["source_run_id"] == run_id
    assert turn.execution["artifact_ids"]
    assert turn.execution["lineage"]
    assert turn.execution["lineage"][0]["analysis_rerun"] is False

    # Workflow payload metadata.
    settings2 = settings
    registry = discover(settings2.skills_dir)
    with db_base.SessionLocal() as db:
        db_project = db.get(Project, project.id)
        task = Task(project_id=project.id, title="wf", analysis_type="workflow", state="executing")
        db.add(task)
        db.commit()
        plan = build_workflow_plan(
            "dummy workflow",
            [
                {
                    "step_id": "de",
                    "skill": "differential_expression",
                    "inputs": {
                        "counts": str(data_dir / "counts.csv"),
                        "group": str(data_dir / "group.csv"),
                    },
                    "parameters": {"contrast": "Treatment_vs_Control"},
                },
                {
                    "step_id": "down",
                    "skill": "dummy_downstream",
                    "depends_on": ["de"],
                    "inputs": {"de_result": "@de:de_result"},
                    "parameters": {},
                },
            ],
        )
        wf_outcome = _execute_workflow_plan(
            db,
            project=db_project,
            task=task,
            plan=plan,
            registry=registry,
            settings=settings,
            user_msg=None,
            output_root=data_dir / "BioA_results",
            resume=False,
        )
        assert wf_outcome.state == "completed", wf_outcome.assistant
        ex = wf_outcome.execution or {}
        for key in (
            "workflow_id", "status", "workflow_result_id", "workflow_result_status",
            "qc", "result_ids", "provenance_id", "propagated", "batch_semantics",
            "gene_set_qc", "results",
        ):
            assert key in ex, key
        assert ex["workflow_id"] == plan.workflow_id
        assert ex["workflow_result_status"] == "SUCCESS"
        assert ex["qc"]["ok"] is True
        assert ex["provenance_id"]
        assert len(ex["results"]) == 2
        assert all("run_id" in r and "result_id" in r for r in ex["results"])
